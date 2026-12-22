"""Backup Sentinel starts, settles and aborts the backups of a cluster switched to `active` (stage 3).

`act(actions, obs, now)` is called by the executor once per tick with the real plan's `start_backup` actions
(`engine.active_actions` lets through only those of a cluster in mode `active`). It never raises. In this order:

1. `settle(now)`: every own backup still open gets its result by its UPID (`GET /nodes/{node}/tasks/{upid}/status`,
   the result is `exitstatus`, seen live): `OK` - ok; `WARNINGS: <n>` - ok with a note; `can't acquire lock` - the
   node was busy (no attempt); anything else (`job errors`, ...) - a failed attempt. Unreadable for LOST_AFTER:
   closed as lost. A start whose answer never came (no UPID) takes the UPID of the vzdump of its guest on its node
   started by this connection right after the record, or is closed "not started" after UNKNOWN_TICKS ticks.
2. `abort_on_stop`: on a global stop or the cluster's own stop, every own OPEN backup of that cluster is aborted,
   once (never a task Backup Sentinel did not start: the writer refuses another user's UPID). Pause aborts nothing.
3. each start, checked LIVE in this order, each failure a held decision row with its reason (REASONS): an open own
   backup of the guest (`own_open`); the cluster's token (`no_connection`); the guest on PVE now (gone, moved,
   locked, a template); a vzdump running on the node (`node_busy` - also the guard after a crash between the POST
   and storing its UPID: level-triggered, no step pointer); the target datastore's backup writers on its PBS
   (`slot_full`; unreadable: `recheck_failed`); one start per node and the datastore's slots per tick; then the
   mode, switches and the cluster's maintenance windows read again from the database (`switched_off` /
   `held_by_switch` / `cluster_maintenance`). Then the own task is
   RECORDED before the POST (the partial unique index is the last guard), the vzdump is started through
   `pve_write.start_vzdump` with the guest's job options (`job_options`), and the UPID is stored with it.
   PVE answering "OK" (the guest is on another node) closes the row "not started" (no attempt); a refusal with a
   status closes it failed (a 403 holds the cluster for PERMISSION_HOLD and makes the readiness read the rights
   again); no answer at all leaves it open as "outcome unknown" - never retried blindly: step 1 settles it.

One `conductor_decisions` row (mode `active`) per carried-out start and one per hold (renewed after 24 h, like
the executor's).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from app import db
from app.services import notifications, pve_tasks, task_log_excerpt, vzdump_log
from app.services.api_client import APIError
from app.services.conductor import backup_request, dryrun, job_options, maintenance, observer, pve_write, readiness
from app.services.conductor.model import Action, Cluster, DsKey, Guest
from app.services.conductor.observer import LOST_PREFIX, Observation
from app.services.conductor.planner import REQUESTED, backup_slots, hourly_due, in_night, is_due
from app.services.conductor.planner import night_due as planner_night_due
from app.services.pbs import fetch_running_tasks, may_list_all_tasks

logger = logging.getLogger(__name__)

MODE = "active"
LOCK_DETAIL = "node_busy"  # conductor_tasks.detail of a backup that gave up on the node's lock (not an attempt)
NOT_STARTED = "not_started"  # PVE started nothing (not an attempt)
STARTING = "starting"  # recorded, the POST not answered yet
UNKNOWN = "outcome unknown"
STOP_DETAIL = "aborted on stop"
ABORT_PREFIX = "aborted"
LOST_AFTER = timedelta(hours=24)  # measured from the row's start (L5: survives a restart)
NO_UPID_LOST_AFTER = timedelta(hours=2)  # a start without UPID whose node's tasks stay unreadable
UNKNOWN_TICKS = 2
PERMISSION_HOLD = timedelta(hours=1)
_ADOPT_SLACK = timedelta(minutes=2)
_DETAIL_MAX = 200
_LOCK_TEXT = "can't acquire lock"
# A3: a vzdump that gave up on the node lock may end "unexpected status" (the worker exits -1); its log says it.
_LOCK_LOG = ("can't acquire lock", "trying to get global lock")
_VERSION_TTL = timedelta(hours=1)
# PVE source (VZDump.pm): a storage keep limit with remove=0 - the fix is keep-all=1 on the storage.
KEEP_LIMIT_TEXT = "max backup limit"

OWN_OPEN = "own_open"
NO_CONNECTION = "no_connection"
NO_TARGET = "no_target"
GUEST_GONE = "guest_gone"
GUEST_MOVED = "guest_moved"
GUEST_LOCKED = "guest_locked"
TEMPLATE = "template"
NODE_BUSY = "node_busy"
SLOT_FULL = "slot_full"
RECHECK_FAILED = "recheck_failed"
GUARD_ONE_START = "guard_one_start"
SWITCHED_OFF = "switched_off"
HELD_BY_SWITCH = "held_by_switch"
PERMISSION_HELD = "permission_hold"
OUTCOME_UNKNOWN = "outcome_unknown"
START_REFUSED = "start_refused"
NOT_STARTED_REASON = "not_started"
GLOBAL_STOP = "global_stop"
CLUSTER_STOP = "cluster_stop"
CLUSTER_MAINTENANCE = "cluster_maintenance"  # a maintenance window of the cluster holds (read fresh)
OUTSIDE_NIGHT = "outside_night"  # stage 3 A4: no new backup outside the cluster's night window
GUEST_REFUSED = "guest_refused"  # R3: PVE refused this guest's start (4xx): left for the rest of the night
REQUEST_GONE = "request_gone"  # the request this start was planned for is withdrawn, expired or served
TARGET_DIFFERS = "target_differs_from_job"  # A6: the target is not where the guest's job wrote (a full backup)
REASONS = (OUTSIDE_NIGHT, TARGET_DIFFERS, GUEST_REFUSED, REQUEST_GONE,
    OWN_OPEN, NO_CONNECTION, NO_TARGET, GUEST_GONE, GUEST_MOVED, GUEST_LOCKED, TEMPLATE, NODE_BUSY, SLOT_FULL,
    RECHECK_FAILED, GUARD_ONE_START, SWITCHED_OFF, HELD_BY_SWITCH, PERMISSION_HELD, OUTCOME_UNKNOWN, START_REFUSED,
    NOT_STARTED_REASON, GLOBAL_STOP, CLUSTER_STOP, CLUSTER_MAINTENANCE,
)  # fmt: skip
# Reasons whose row is written once per hold (the planner plans the held start again every minute).
_HOLD_REASONS = {
    REQUEST_GONE,
    OUTSIDE_NIGHT,
    GUEST_REFUSED,
    TARGET_DIFFERS,
    OWN_OPEN, NO_CONNECTION, NO_TARGET, GUEST_GONE, GUEST_MOVED, GUEST_LOCKED, TEMPLATE, NODE_BUSY, SLOT_FULL,
    RECHECK_FAILED, GUARD_ONE_START, SWITCHED_OFF, HELD_BY_SWITCH, PERMISSION_HELD, CLUSTER_MAINTENANCE,
}  # fmt: skip
# Rows of a start that did not happen (the view says "not started"): the holds and PVE's refusal / no start.
NOT_STARTED_REASONS = frozenset(_HOLD_REASONS | {START_REFUSED, NOT_STARTED_REASON})
_HELD_UNSEEN = timedelta(hours=1)
_HELD_RENEW = timedelta(hours=24)

# In memory (a restart starts these again; each errs on the safe side):
_unreadable_since: dict[int, datetime] = {}  # own backup id -> its status first found unreadable
_unknown_ticks: dict[int, int] = {}  # own backup id without UPID -> ticks waited
_permission_held: dict[int, datetime] = {}  # cluster id -> no start before
_held_rows: dict[tuple, tuple[str, datetime, datetime]] = {}  # (kind, cluster, group, node) -> (reason, first, seen)
_versions: dict[int, tuple[datetime, tuple[int, int] | None]] = {}  # cluster id -> (asked, PVE version)
_logged: dict[tuple, datetime] = {}  # (what, key) -> logged at (once a day)


def reset() -> None:
    """Forget what is kept between ticks (tests)."""
    _held_why.clear()
    _held_task.clear()
    _target_held.clear()
    _unobserved_since.clear()
    _locked_since.clear()
    _guest_refused.clear()
    for memo in (_unreadable_since, _unknown_ticks, _permission_held, _held_rows, _versions, _logged):
        memo.clear()


def _once_a_day(what: tuple, now: datetime) -> bool:
    last = _logged.get(what)
    if last is not None and now - last < timedelta(days=1):
        return False
    _logged[what] = now
    return True


def _has_token(cluster: Mapping[str, Any] | None) -> bool:
    return bool(cluster and cluster.get("api_user") and cluster.get("token_id") and cluster.get("token_secret"))


def _vmid(group: str) -> int | None:
    _kind, _, ident = group.partition("/")
    return int(ident) if ident.isdigit() else None


_held_why: dict[int, tuple[datetime, str]] = {}  # cluster id -> (when, PVE's refusal) while held
# cluster id -> the own task of the refused start: a held row names it, so the Run tab shows PVE's refusal
_held_task: dict[int, int] = {}
_guest_refused: dict[tuple[int, int], tuple[datetime, str]] = {}  # (cluster, vmid) -> (left until, PVE's refusal)


def refused_guests(cluster_id: int, now: datetime) -> dict[int, str]:
    """Guests PVE refused tonight (4xx), needing attention: vmid -> PVE's refusal."""
    return {v: why for (c, v), (until, why) in _guest_refused.items() if c == cluster_id and until > now}


_locked_since: dict[tuple[int, int], datetime] = {}  # (cluster, vmid) -> PVE lock first seen at a start
LOCKED_TOO_LONG = timedelta(hours=2)
_target_held: dict[int, dict[int, tuple[str, list[str]]]] = {}  # cluster -> vmid -> (target, the jobs' storages)


def target_held(cluster_id: int) -> dict[int, tuple[str, list[str]]]:
    """Guests held because their target is not where their job wrote (A6), until an admin confirms."""
    return dict(_target_held.get(cluster_id, {}))


def confirm_target(cluster_id: int, vmid: int, storage: str) -> None:
    db.add_confirmed_targets(cluster_id, [f"{vmid}@{storage}"])
    _target_held.get(cluster_id, {}).pop(vmid, None)


def held(cluster_id: int, now: datetime) -> str | None:
    """Why the cluster's backups are held after PVE refused a start (None: not held)."""
    until = _permission_held.get(cluster_id)
    why = _held_why.get(cluster_id)
    return why[1] if until is not None and until > now and why else None


def pve_reason(exc: BaseException) -> str:
    """PVE's refusal in a few words: its message plus the `errors` object that names the parameter."""
    import json
    import re as _re

    text = _re.sub(r"^\S+ API returned HTTP \d+ for (?:[A-Z]+ )?\S+: ", "", str(exc), flags=_re.S).strip()
    try:
        body = json.loads(text)
    except ValueError:
        return text[:_DETAIL_MAX] or type(exc).__name__
    if not isinstance(body, dict):
        return text[:_DETAIL_MAX]
    parts = [str(body.get("message") or "").strip()]
    errors = body.get("errors")
    if isinstance(errors, dict):
        parts += [f"{k}: {v}" for k, v in sorted(errors.items())]
    return "; ".join(p for p in parts if p)[:_DETAIL_MAX] or text[:_DETAIL_MAX]


def _short(exc: BaseException) -> str:
    from app.services.conductor.executor import short  # (the executor imports this module)

    return short(exc)


def _clusters() -> dict[int, Mapping[str, Any]]:
    return {c["id"]: c for c in db.list_clusters()}


def _clusters_or_none() -> dict[int, Mapping[str, Any]]:
    try:
        return _clusters()
    except Exception:
        logger.exception("Conductor: clusters unreadable")
        return {}


def _users(cluster: Mapping[str, Any]) -> tuple[str, ...]:
    """The UPID user of this connection's tasks: `user@realm!token` (a token's task always carries the token, PVE
    source; fact 3 answered by the source)."""
    return (f"{cluster.get('api_user') or ''}!{cluster.get('token_id') or ''}",)


def _time(value: Any, default: datetime) -> datetime:
    try:
        return datetime.fromtimestamp(int(value), UTC)
    except TypeError, ValueError:
        return default


# --- 1. settle ---


def result_of(exitstatus: str | None, detail: str) -> tuple[bool | None, str]:
    """(ok, detail) of an own backup by PVE's `exitstatus` (and the row's detail so far)."""
    detail = str(detail or "")
    if detail in (STARTING, UNKNOWN):
        detail = ""
    if exitstatus is None:
        return None, f"{detail}: unknown" if detail else "unknown"
    if detail.startswith(ABORT_PREFIX):  # Backup Sentinel aborted it: no result, no failed attempt
        return None, f"{detail}: {exitstatus}"[:_DETAIL_MAX]
    if _LOCK_TEXT in exitstatus:  # fact 2: gave up on the node's lock - the node was busy, not a failure
        return False, f"{LOCK_DETAIL}: {exitstatus}"[:_DETAIL_MAX]
    manual = detail.startswith("manual")
    if exitstatus == "OK":
        return True, detail
    if exitstatus.startswith("WARNINGS"):
        note = f"warnings: {exitstatus.partition(':')[2].strip()}"
        return True, (f"{detail}; {note}" if manual else note)[:_DETAIL_MAX]
    return False, (f"manual: {exitstatus}" if manual else exitstatus)[:_DETAIL_MAX]


def settle(now: datetime) -> set[tuple[int, int]]:
    """Close every open own backup that no longer runs, with its result (see the module docstring). Returns the
    guests (cluster id, vmid) whose backup was open when this tick's plan was made: none of them is started again
    in this tick (the plan did not know the result yet - a failure must first count as an attempt)."""
    rows = db.open_own_backups()
    clusters = _clusters() if rows else {}
    open_ids = {r["id"] for r in rows}
    for row in rows:
        try:
            cluster = clusters.get(row["cluster_id"])
            if not _has_token(cluster):
                db.finish_own_task(row["id"], ended_at=now, ok=None,
                                   detail=f"{LOST_PREFIX} the cluster's connection is gone")  # fmt: skip
                continue
            if row["upid"]:
                _settle_one(row, cluster, now)
            else:
                _adopt_or_wait(row, cluster, now)
        except Exception:
            logger.exception("Conductor: settling own backup %s (%s) failed", row["id"], row["upid"])
    for memo in (_unreadable_since, _unknown_ticks):
        for task_id in [i for i in memo if i not in open_ids]:
            del memo[task_id]
    return {(r["cluster_id"], r["vmid"]) for r in rows}


def _notify(kind: str, subject: str, detail: str = "", *, of: tuple[Any, Any] | None = None, **params: Any) -> None:
    """`of`: (cluster id, vmid) of the subject's guest - its name is shown beside the vmid."""
    try:
        if of is not None:
            from app.services.conductor import guest_names

            params["guest"] = lambda: guest_names.of_cluster(int(of[0])).get(int(of[1]), "")
        notifications.notify_conductor(kind, subject, detail, **params)
    except Exception:  # a notification never stops the backups
        logger.exception("Conductor: notification %s for %s failed", kind, subject)


def _of(row: Mapping[str, Any]) -> tuple[Any, Any] | None:
    return (row["cluster_id"], row["vmid"]) if row.get("cluster_id") is not None else None


def _subject(cluster: Mapping[str, Any], row: Mapping[str, Any]) -> str:
    return f"{cluster.get('name') or cluster.get('id')}/{row['vmid']}"


def notify_state(obs: Observation, now: datetime) -> None:
    """The state's own alerts: a guest that failed twice this backup day (once per guest and day), an own
    emergency backup job not pushed for two days (once per job and day)."""
    from app.services.conductor import emergency_backup

    names = {c["id"]: c.get("name") or str(c["id"]) for c in db.list_clusters()}
    days = {c.id: c.day_start for c in obs.state.clusters}
    for cid, vmid in observer.attention(obs.state):
        if cid in days and next((c.mode for c in obs.state.clusters if c.id == cid), "") == MODE:
            _notify("backup_failed_twice", f"{names.get(cid, cid)}/{vmid}", f"{days[cid]:%Y-%m-%d}", of=(cid, vmid))
    for c in obs.state.clusters:  # A4: a guest still due when the night ends was not done (carried to tonight)
        if c.mode != MODE or c.night_end is None or now < c.night_end:
            continue
        row = db.get_conductor_cluster(c.id)
        guests = [g for g in obs.state.guests if g.cluster_id == c.id]
        # A night is judged once, by the first cycle after its end that sees the cluster's guests: a guest a
        # settings change makes due later in the day (weekly -> daily, another target) was not due then.
        if not guests or row.get("night_judged_for") == c.day_start:
            continue
        db.set_conductor_cluster(c.id, night_judged_for=c.day_start)
        since = row.get("active_since")
        if since is not None and since > c.day_start:  # R2: active only since this night began - not its miss
            continue
        if missed_by_maintenance(c):  # a planned pause, not an alarm: the night list names it with its reason
            continue
        for g in guests:
            if g.plan.backup and g.target is not None and not g.needs_attention and \
                    not g.gone and planner_night_due(g, obs.state.snaps.get(g.target), c):  # fmt: skip
                _notify("backup_missed", f"{names.get(c.id, c.id)}/{g.vmid}", f"{c.day_start:%Y-%m-%d}",
                        of=(c.id, g.vmid))  # fmt: skip
    _notify_hourly_missed(obs, now, names)
    _notify_emergency_runs(obs, now, names)
    _notify_foreign_jobs(obs, now, names)
    _notify_unreachable_targets(obs, now, names)
    for c in obs.state.clusters:
        if c.mode == MODE:
            for jid in emergency_backup.stale(c.id, now):
                _notify("emergency_backup_stale", f"{names.get(c.id, c.id)}/{jid}")


def missed_by_maintenance(c: Cluster) -> bool:
    """Whether a maintenance window of the cluster overlapped this backup day's night window [day_start,
    night_end): the guests still due then did not run because of a planned pause - no `backup_missed` alarm."""
    end = c.night_end if c.night_end is not None else c.day_start + timedelta(days=1)
    return bool(maintenance.during(c.maintenance, c.day_start, end))


def _hourly_all_in_maintenance(c: Cluster, plan: Any, day: Any, tz: Any, start: Any, end: Any) -> bool:
    """Whether every slot of the guest's day lies inside a maintenance window of its cluster (no alarm)."""
    from app.services.conductor import cadence

    slots = cadence.slots(day, tz, plan.hourly_every or 1, start, end)
    return bool(slots) and all(maintenance.covers(c.maintenance, slot) for slot in slots)


def _notify_emergency_runs(obs: Observation, now: datetime, names: Mapping[int, str]) -> None:
    """L2: a finished run of one of Backup Sentinel's emergency backup jobs on an active cluster's node (the scheduled
    run, id "" and user root@pam, `emergency_backup.is_emergency_run`) - once per run. From the finished runs the
    observer reads anyway (cached, `observer._recent_runs`)."""
    from zoneinfo import ZoneInfo

    from app.config import DEFAULT_TIMEZONE
    from app.services.conductor import emergency_backup

    tz = ZoneInfo(DEFAULT_TIMEZONE)
    rows = None
    for c in obs.state.clusters:
        if c.mode != MODE:
            continue
        rows = rows if rows is not None else _clusters()
        row = rows.get(c.id)
        if row is None:
            continue
        for n in obs.state.nodes:
            if n.cluster_id != c.id or not n.online:
                continue
            for run in observer._recent_runs(row, n.name, now):
                if str(run.get("id") or "") or run.get("user") != "root@pam" or not run.get("endtime"):
                    continue
                started = _time(run.get("starttime"), now)
                if not emergency_backup.is_emergency_run(c.id, started):
                    continue
                ended = _time(run["endtime"], now)
                detail = f"{started.astimezone(tz):%Y-%m-%d %H:%M} – {ended.astimezone(tz):%H:%M}"
                _notify("emergency_backup_ran", f"{names.get(c.id, c.id)}/{n.name}", detail,
                        status=str(run.get("status") or ""))  # fmt: skip


def _notify_foreign_jobs(obs: Observation, now: datetime, names: Mapping[int, str]) -> None:
    """L2: an enabled PVE backup job that is not Backup Sentinel's on an active cluster (the takeover switched them all
    off: someone switched one on or made a new one) - from the stored job inventory, once per job and day."""
    from app.services.conductor import emergency_backup

    rows = None
    for c in obs.state.clusters:
        if c.mode != MODE:
            continue
        rows = rows if rows is not None else _clusters()
        synced = (rows.get(c.id) or {}).get("last_pve_sync_success_at")
        since = db.get_conductor_cluster(c.id).get("active_since")
        if synced is None or (since is not None and synced <= since):  # the inventory is from before the takeover
            continue
        for job in db.list_scheduled_jobs(c.id):
            if job.get("owner_kind") != "cluster" or job.get("kind") != "backup" or not job.get("enabled"):
                continue
            if str(job.get("job_id") or "").startswith(emergency_backup.JOB_PREFIX):  # (the sync stores none)
                continue
            _notify("foreign_backup_job", f"{names.get(c.id, c.id)}/{job['job_id']}", f"{now:%Y-%m-%d}",
                    storage=str(job.get("storage") or ""))  # fmt: skip


UNREACHABLE_AFTER = timedelta(minutes=15)  # a target is announced only after it went unobserved this long
_unobserved_since: dict[tuple[str, str], datetime] = {}  # target datastore -> the first tick of its current gap


def _unobserved_why(host: str, store: str) -> str:
    """Why the last observation left the datastore unknown, in the server's own words ("" when not kept)."""
    why = observer.unreadable()
    return str(why.get(("datastore", host, store)) or why.get(("pbs", host)) or why.get(("pbs_config", host)) or "")


def _notify_unreachable_targets(obs: Observation, now: datetime, names: Mapping[int, str]) -> None:
    """L2: in an active cluster's night a target datastore of its guests that has not been observed for
    `UNREACHABLE_AFTER` without a break (its PBS does not answer, or the datastore is in maintenance) - once per
    target in 24 hours, with the reason and since when. A single read that fails is no alarm: the PBS is asked
    again after five minutes (`observer.RETRY_AFTER_S`), and a gap that closes before the limit is forgotten."""
    from zoneinfo import ZoneInfo

    from app.config import DEFAULT_TIMEZONE

    known = {d.key: d.known for d in obs.state.datastores}
    for key in [k for k in _unobserved_since if known.get(k, False)]:
        del _unobserved_since[key]
    for key, seen in known.items():
        if not seen:
            _unobserved_since.setdefault(key, now)
    for c in obs.state.clusters:
        if c.mode != MODE or not (c.day_start <= now and (c.night_end is None or now < c.night_end)):
            continue
        targets = {(g.target[0], g.target[1]) for g in obs.state.guests
                   if g.cluster_id == c.id and g.plan.backup and g.target is not None and not g.gone}  # fmt: skip
        for host, store in sorted(targets):
            since = _unobserved_since.get((host, store))
            if since is None or now - since < UNREACHABLE_AFTER:
                continue
            _notify("backup_target_unreachable", f"{names.get(c.id, c.id)}/{host}/{store}",
                    minutes=int((now - since).total_seconds() // 60),
                    since=since.astimezone(ZoneInfo(DEFAULT_TIMEZONE)).strftime("%d.%m.%Y %H:%M"),
                    reason=_unobserved_why(host, store) or notifications.ts("conductor_backup.unreachable_no_reason"))  # fmt: skip


def _notify_hourly_missed(obs: Observation, now: datetime, names: Mapping[int, str]) -> None:
    """D1: once today's daytime window has ended, an hourly guest of an active cluster that has NO backup ended
    within it is announced once per guest and day (`hourly_missed`). A single skipped slot is not: the next slot
    counts (missed slots are never caught up). The window is judged once (`hourly_judged_for`). A guest all of
    whose slots that day lay inside a maintenance window of its cluster is not announced (a planned pause)."""
    from zoneinfo import ZoneInfo

    from app.config import DEFAULT_TIMEZONE
    from app.services.conductor import app_defaults, cadence
    from app.services.conductor import settings as chain

    tz = ZoneInfo(DEFAULT_TIMEZONE)
    app = None
    for c in obs.state.clusters:
        if c.mode != MODE:
            continue
        hourly = [g for g in obs.state.guests if g.cluster_id == c.id and g.plan.cadence == "hourly"
                  and g.plan.backup and g.target is not None and not g.gone]  # fmt: skip
        if not hourly:
            continue
        app = app if app is not None else app_defaults.load()
        row = db.get_conductor_cluster(c.id)
        start = chain.resolve_cluster_value("hourly_start", row, app).value
        end = chain.resolve_cluster_value("hourly_end", row, app).value
        day = now.astimezone(tz).date()
        begin, finish = cadence.window(day, tz, start, end)
        if now < finish or row.get("hourly_judged_for") == day:
            continue
        # The window is judged once, after its end: a guest switched to hourly later that day missed no slot.
        db.set_conductor_cluster(c.id, hourly_judged_for=day)
        since = row.get("active_since")
        if since is not None and since > begin:  # active only since the window began: not its miss
            continue
        for g in hourly:
            if _hourly_all_in_maintenance(c, g.plan, day, tz, start, end):  # slots in a planned pause: no alarm
                continue
            ended = [s.ended for s in obs.state.snaps.get(g.target, ()) if s.ended is not None]
            if not any(begin <= e <= finish for e in ended):
                _notify("hourly_missed", f"{names.get(c.id, c.id)}/{g.vmid}", f"{day:%Y-%m-%d}", of=(c.id, g.vmid))


def _settle_one(row: Mapping[str, Any], cluster: Mapping[str, Any], now: datetime) -> None:
    upid = row["upid"]
    node = row["node"] or pve_tasks.upid_node(upid) or ""
    try:
        status = pve_tasks.task_status(cluster, node, upid)
    except Exception as exc:
        first = _unreadable_since.setdefault(row["id"], now)
        # L5: measured from the row (it survives a restart; the memo only keeps the first warning to once)
        if now - row["started_at"] >= LOST_AFTER:
            logger.warning("Conductor: status of own backup %s unreadable for 24 h; settled as lost", upid)
            db.finish_own_task(row["id"], ended_at=now, ok=None,
                               detail=f"{LOST_PREFIX} status unreadable for 24 h: {_short(exc)}"[:_DETAIL_MAX])  # fmt: skip
            _notify("backup_unknown", _subject(cluster, row), f"{now:%Y-%m-%d}", of=_of(row))  # once per guest and day
        elif first == now:
            logger.warning("Conductor: status of own backup %s unreadable (%s); asked again next tick", upid, exc)
        return
    _unreadable_since.pop(row["id"], None)
    if status.get("status") != "stopped":
        return
    exitstatus = status.get("exitstatus")
    ok, detail = result_of(str(exitstatus) if exitstatus is not None else None, row["detail"])
    ended = _time(status["endtime"], now) if status.get("endtime") else now
    attempt = ok is False and not detail.startswith((LOCK_DETAIL, NOT_STARTED))
    warned = ok is True and str(exitstatus or "").startswith("WARNINGS")
    reason = ""
    lines: list[str] | None = None
    if (
        attempt or warned
    ):  # the guest's reason is in the log only (the exit status says "job errors" or "unexpected status")
        try:
            lines = pve_tasks.task_log(cluster, node, upid)
        except Exception as exc:
            logger.info("Conductor: log of own backup %s unreadable (%s); no excerpt kept", upid, exc)
    if attempt:
        lines = lines or []
        if any(text in line for line in lines[-20:] for text in _LOCK_LOG):  # A3: it waited for the node lock
            attempt = False
            detail = f"{LOCK_DETAIL}: {exitstatus} (the log says it waited for the node's lock)"[:_DETAIL_MAX]
        else:
            reason = pve_tasks.failure_reason(lines)
            if reason:
                detail = f"{detail}: {reason}"[:_DETAIL_MAX]
    db.finish_own_task(row["id"], ended_at=ended, ok=ok, detail=detail)
    if ok:
        _keep_transferred(row, cluster, node)
    # the lines of the log that say why (not for a backup that waited for the node's lock: no failure)
    excerpt = task_log_excerpt.excerpt(lines) if lines and (attempt or warned) else ""
    if warned and not task_log_excerpt.error_lines(excerpt):
        excerpt = ""  # warnings without a line that names them: nothing to keep
    if excerpt:
        try:
            db.note_own_task_log(row["id"], excerpt)
        except Exception:
            logger.exception("Conductor: the log excerpt of own backup %s was not kept", row["id"])
    # (a backup on request reports its own failure: `backup_request.tend`)
    if attempt and row.get("request_id") is None and not detail.startswith("manual"):
        note = reason or str(exitstatus)
        if KEEP_LIMIT_TEXT in reason:
            from app.i18n import ts

            note = f"{reason}\n{ts('conductor_backup.notify_keep_limit_hint')}"
        # (the line the reason came from is in the detail already)
        log = "\n".join(
            x for x in task_log_excerpt.notification_lines(excerpt).splitlines() if not reason or reason not in x
        )
        _notify("backup_failed", _subject(cluster, row), f"{row['id']}: {note}", log=log, of=_of(row))
    level = logging.INFO if ok is not False or detail.startswith(LOCK_DETAIL) else logging.WARNING
    logger.log(level, "Conductor: own backup of guest %s on %s ended: %s", row["vmid"], node, exitstatus)


TRANSFERRED_TAIL = 60  # log lines read for what a backup transferred: the line stands just before its end


def _keep_transferred(row: Mapping[str, Any], cluster: Mapping[str, Any], node: str) -> None:
    """Keep what an own backup that just ended well transferred, from the end of its vzdump log: the timeline
    shows it at once (else it comes with the next PVE sync, from the same log). Read-only; a log that cannot be
    read or names no amount leaves it open."""
    try:
        lines, _first = pve_tasks.task_log_tail(cluster, node, row["upid"], TRANSFERRED_TAIL)
        transferred = vzdump_log.transferred_bytes(lines)
        if transferred is not None:
            db.note_backup_bytes(row["id"], transferred)
    except Exception as exc:
        logger.info("Conductor: what own backup %s transferred was not read (%s)", row["upid"], exc)


def _adopt_or_wait(row: Mapping[str, Any], cluster: Mapping[str, Any], now: datetime) -> None:
    """A start whose answer never came (or a crash before it): the vzdump of its guest on its node by this
    connection, started from the record on (2 minutes slack), running or finished, takes the row; another user's
    such task means ours did not start; nothing after UNKNOWN_TICKS ticks: closed "not started"."""
    own = db.own_upids(now - timedelta(days=35))
    since = row["started_at"] - _ADOPT_SLACK
    try:
        seen = pve_tasks.node_tasks(cluster, row["node"], running=True, vmid=row["vmid"])
        seen += pve_tasks.node_tasks(cluster, row["node"], running=False, vmid=row["vmid"], since=since)
    except Exception as exc:
        if now - row["started_at"] >= NO_UPID_LOST_AFTER:  # L5: from the row - a restart does not reset it
            db.finish_own_task(row["id"], ended_at=now, ok=None,
                               detail=f"{LOST_PREFIX} no UPID and the node's tasks unreadable for 2 h: {_short(exc)}"[:_DETAIL_MAX])  # fmt: skip
            _notify("backup_unknown", _subject(cluster, row), f"{now:%Y-%m-%d}", of=_of(row))
            logger.warning("Conductor: own backup %s without UPID closed as lost after 2 h", row["id"])
            return
        logger.warning("Conductor: tasks of node %s unreadable (%s); own backup %s waits", row["node"], exc, row["id"])
        return
    candidates = sorted(
        (
            t
            for t in seen
            if str(t.get("id") or "") == str(row["vmid"])
            and t.get("upid")
            and t["upid"] not in own
            and _time(t.get("starttime"), now) >= since
        ),
        key=lambda t: int(t.get("starttime") or 0),
    )
    mine = [t for t in candidates if t.get("user") in _users(cluster)]
    if mine:
        db.adopt_own_task(row["id"], mine[0]["upid"])
        _unknown_ticks.pop(row["id"], None)
        logger.info("Conductor: own backup of guest %s of unknown outcome adopted as %s", row["vmid"], mine[0]["upid"])
        return
    if candidates:
        _unknown_ticks.pop(row["id"], None)
        db.finish_own_task(row["id"], ended_at=now, ok=False,
                           detail=f"{NOT_STARTED}: {UNKNOWN}; the vzdump of the guest is {candidates[0].get('user')}'s"[:_DETAIL_MAX])  # fmt: skip
        return
    ticks = _unknown_ticks.get(row["id"], 0) + 1
    _unknown_ticks[row["id"]] = ticks
    if ticks >= UNKNOWN_TICKS:
        _unknown_ticks.pop(row["id"], None)
        db.finish_own_task(row["id"], ended_at=now, ok=False, detail=f"{NOT_STARTED}: {UNKNOWN}")
        _notify("backup_unknown", _subject(cluster, row), f"{now:%Y-%m-%d}", of=_of(row))  # once per guest and day
        logger.warning("Conductor: own backup of guest %s of unknown outcome: no task seen; closed", row["vmid"])


# --- decision rows ---


class _Rows:
    def __init__(self, now: datetime) -> None:
        self.now = now
        self.rows: list[dict[str, Any]] = []

    def add(self, action: Action, *, seconds: int = 0, upid: str = "", task_id: int | None = None,
            reason: str | None = None) -> None:  # fmt: skip
        key = (action.kind, action.cluster_id, action.group, action.node, action.upid)
        if reason in _HOLD_REASONS:
            held = _held_rows.get(key)
            if held is not None and held[0] == reason and self.now - held[1] < _HELD_RENEW:
                _held_rows[key] = (reason, held[1], self.now)
                return
            _held_rows[key] = (reason, self.now, self.now)
        else:
            _held_rows.pop(key, None)
        row = dryrun.decision_row(action, self.now, seconds, mode=MODE)
        row["upid"] = upid or action.upid
        row["task_id"] = task_id
        if reason is not None:
            row["reason"] = reason
        self.rows.append(row)

    def write(self) -> None:
        if not self.rows:
            return
        try:
            db.insert_conductor_decisions(self.rows)
        except Exception:
            logger.exception("Conductor: %d decision row(s) of the backups not written", len(self.rows))


def _forget_held(now: datetime) -> None:
    for key in [k for k, (_r, _f, seen) in _held_rows.items() if now - seen >= _HELD_UNSEEN]:
        del _held_rows[key]


# --- the switches, read again ---


def _fresh_switches(now: datetime) -> tuple[datetime | None, bool, dict[str, datetime], dict, dict]:
    pause, stopped, maintenance = observer._switches(now)
    clusters, nodes = observer.cluster_switches(now)
    return pause, stopped, maintenance, clusters, nodes


def night_now(cluster_id: int, now: datetime) -> bool:
    """Read fresh from the settings: whether `now` lies in the cluster's night window (start_time until night_end,
    app time zone) - the executor's own check before a start, the same rule as the planner's."""
    from zoneinfo import ZoneInfo

    from app.config import DEFAULT_TIMEZONE
    from app.services.conductor import app_defaults
    from app.services.conductor import settings as chain

    stored = db.get_conductor_cluster(cluster_id)
    app = app_defaults.load()
    start = observer._hhmm(chain._hhmm(chain.resolve_cluster_value("start_time", stored, app).value))
    end = observer._hhmm(chain._hhmm(chain.resolve_cluster_value("night_end", stored, app).value))
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    begun = observer.day_start(now, tz, start)
    return now < observer.night_end_after(begun, tz, end)


def _window_end(cluster_id: int, now: datetime) -> datetime:
    """The end of today's daytime window of the hourly cadence (at least an hour from now)."""
    from zoneinfo import ZoneInfo

    from app.config import DEFAULT_TIMEZONE
    from app.services.conductor import app_defaults, cadence
    from app.services.conductor import settings as chain

    stored = db.get_conductor_cluster(cluster_id)
    app = app_defaults.load()
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    _begin, finish = cadence.window(now.astimezone(tz).date(), tz,
                                    chain.resolve_cluster_value("hourly_start", stored, app).value,
                                    chain.resolve_cluster_value("hourly_end", stored, app).value)  # fmt: skip
    return max(finish, now + timedelta(hours=1))


def hourly_window_now(cluster_id: int, now: datetime) -> bool:
    """Read fresh from the settings: whether `now` lies in the cluster's daytime window of the hourly cadence (D1) -
    an hourly guest's run may start there outside the night window."""
    from zoneinfo import ZoneInfo

    from app.config import DEFAULT_TIMEZONE
    from app.services.conductor import app_defaults, cadence
    from app.services.conductor import settings as chain

    stored = db.get_conductor_cluster(cluster_id)
    app = app_defaults.load()
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    begin, finish = cadence.window(now.astimezone(tz).date(), tz,
                                   chain.resolve_cluster_value("hourly_start", stored, app).value,
                                   chain.resolve_cluster_value("hourly_end", stored, app).value)  # fmt: skip
    return begin <= now < finish


# --- 2. abort on stop ---


def abort_on_stop(obs: Observation, now: datetime, rows: _Rows | None = None) -> None:
    """Global stop or the cluster's stop (read fresh): every own OPEN backup of the cluster, once."""
    own_rows = rows or _Rows(now)
    try:
        _pause, stopped, _maint, clusters, _nodes = _fresh_switches(now)
    except Exception:
        logger.exception("Conductor: switches unreadable; no abort on stop this tick")
        return
    stopped_clusters = {cid for cid, (_p, stop) in clusters.items() if stop}
    if not stopped and not stopped_clusters:
        return
    by_id = None
    for own in db.open_own_backups():
        if not (stopped or own["cluster_id"] in stopped_clusters) or not own["upid"]:
            continue
        if str(own["detail"] or "").startswith(ABORT_PREFIX):
            continue  # sent already
        by_id = by_id if by_id is not None else _clusters()
        cluster = by_id.get(own["cluster_id"])
        if not _has_token(cluster):
            continue
        reason = GLOBAL_STOP if stopped else CLUSTER_STOP
        try:
            pve_write.abort_backup(cluster, own["node"], own["upid"], auth_user=str(cluster["api_user"]),
                                   token_id=str(cluster["token_id"]))  # fmt: skip
        except (ValueError, APIError) as exc:
            if _once_a_day(("abort", own["upid"]), now):
                logger.warning("Conductor: abort of own backup %s failed: %s", own["upid"], exc)
            continue
        db.note_own_task(own["id"], STOP_DETAIL)
        action = Action(kind="abort", ds=(own["pbs_host"], own["store"]), ns=own["ns"], group=own["grp"],
                        node=own["node"], cluster_id=own["cluster_id"], upid=own["upid"], reason=reason)  # fmt: skip
        own_rows.add(action, task_id=own["id"])
    if rows is None:
        own_rows.write()


# --- 3. starts ---


class _Run:
    """One tick of the starts: what PVE and PBS run now (asked once each), the guards, the rows."""

    def __init__(self, obs: Observation, now: datetime, rows: _Rows, settled: set[tuple[int, int]]) -> None:
        self.obs = obs
        self.now = now
        self.rows = rows
        self.clusters = _clusters()
        self.guests: dict[tuple[int, str], Guest] = {(g.cluster_id, g.group): g for g in obs.state.guests}
        self.datastores = {d.key: d for d in obs.state.datastores}
        # open now, or open when the plan was made (settled in this tick): never started again in this tick
        self.open_guests = {(r["cluster_id"], r["vmid"]) for r in db.open_own_backups()} | settled
        self._resources: dict[int, dict[int, dict[str, Any]] | None] = {}
        self._node_running: dict[tuple[int, str], list[dict[str, Any]] | None] = {}
        self._pbs_running: dict[str, list[dict[str, Any]] | None] = {}
        self._jobs: dict[int, list[dict[str, Any]]] = {}
        self._policies: dict[int, dict[int, dict[str, Any]]] = {}
        self._confirmed: dict[int, set[str]] = {}
        self.started_nodes: set[tuple[int, str]] = set()
        self.started_on: dict[DsKey, int] = {}

    # live reads, once per tick

    def resources(self, cid: int, cluster: Mapping[str, Any]) -> dict[int, dict[str, Any]] | None:
        if cid not in self._resources:
            try:
                self._resources[cid] = pve_tasks.vm_resources(cluster)
                self.follow_moves(cid, self._resources[cid] or {})
            except Exception as exc:
                logger.warning("Conductor: guests of cluster %s unreadable (%s); nothing started there", cid, exc)
                self._resources[cid] = None
        return self._resources[cid]

    def follow_moves(self, cid: int, live: Mapping[int, Mapping[str, Any]]) -> None:
        """Guests PVE shows on another node than the plan had them on (migrated since the last inventory sync):
        their node is stored now, so the next tick plans them where they are. This tick's start of such a guest
        is held (`guest_moved`); without this it was held every tick until the hourly sync, and with it every
        other guest waiting behind it on the old node."""
        moved = {}
        for (guest_cid, _group), guest in self.guests.items():
            row = live.get(guest.vmid) if guest_cid == cid else None
            node = str(row.get("node") or "") if row else ""
            if node and node != guest.node:
                moved[guest.vmid] = node
        if not moved:
            return
        try:
            db.set_guest_nodes(cid, moved)
            logger.info("Conductor: %d guest(s) of cluster %s are on another node now: %s", len(moved), cid, moved)
        except Exception:
            logger.exception("Conductor: the new nodes of moved guests of cluster %s could not be stored", cid)

    def node_running(self, cid: int, cluster: Mapping[str, Any], node: str) -> list[dict[str, Any]] | None:
        if (cid, node) not in self._node_running:
            try:
                self._node_running[(cid, node)] = pve_tasks.node_tasks(cluster, node, running=True)
            except Exception as exc:
                logger.warning("Conductor: running tasks of node %s unreadable (%s); nothing started there", node, exc)
                self._node_running[(cid, node)] = None
        return self._node_running[(cid, node)]

    def pbs_running(self, host: str) -> list[dict[str, Any]] | None:
        if host not in self._pbs_running:
            from app.services.conductor.executor import connection_for  # (the executor imports this module)

            value = None
            try:
                conn = connection_for(host)
                if conn is None:
                    logger.warning("Conductor: no PBS connection with a token for %s; no backup started to it", host)
                elif not may_list_all_tasks(dict(conn)):
                    logger.warning("Conductor: the connection of PBS %s may not list all tasks; no backup started"
                                   " to it", host)  # fmt: skip
                else:
                    value = fetch_running_tasks(dict(conn))
            except Exception as exc:
                logger.warning("Conductor: running tasks of PBS %s unreadable (%s); no backup started to it", host, exc)
            self._pbs_running[host] = value
        return self._pbs_running[host]

    def locked_too_long(self, cid: int, vmid: int, lock: str, cluster: Mapping[str, Any]) -> None:
        """A7: a guest PVE keeps locked for more than LOCKED_TOO_LONG in the night is reported (once a day)."""
        first = _locked_since.setdefault((cid, vmid), self.now)
        if self.now - first >= LOCKED_TOO_LONG:
            _notify("backup_guest_locked", f"{cluster.get('name') or cid}/{vmid}", f"{self.now:%Y-%m-%d}", lock=lock,
                    of=(cid, vmid))  # fmt: skip

    def target_differs(self, cid: int, vmid: int, storage: str, all_vmids: set[int]) -> bool:
        """A6: no taken-over job wrote the guest to `storage`, but one wrote it elsewhere: a switch of target (a full
        backup, the dirty bitmap is lost) - held until an admin confirms it."""
        self._load_jobs(cid)
        jobs = self._jobs[cid]
        here = any(job_options.covers(j, vmid, all_vmids) and str(j.get("storage")) == storage for j in jobs)
        elsewhere = [str(j.get("storage")) for j in jobs if job_options.covers(j, vmid, all_vmids)
                     and str(j.get("storage")) != storage]  # fmt: skip
        if here or not elsewhere:
            return False
        if cid not in self._confirmed:
            self._confirmed[cid] = db.confirmed_targets(cid)
        if f"{vmid}@{storage}" in self._confirmed[cid]:
            return False
        _target_held.setdefault(cid, {})[vmid] = (storage, sorted(set(elsewhere)))
        return True

    def _load_jobs(self, cid: int) -> None:
        if cid not in self._jobs:
            self._jobs[cid] = [dict(r["original"] or {}) for r in db.list_cluster_takeover(cid, kind="pve_backup_job")]
            self._policies[cid] = db.list_guest_conductor(cid)

    def options(self, cid: int, vmid: int, guest: Guest, all_vmids: set[int]) -> job_options.VzdumpOptions:
        if cid not in self._jobs:
            self._jobs[cid] = [dict(r["original"] or {}) for r in db.list_cluster_takeover(cid, kind="pve_backup_job")]
            self._policies[cid] = db.list_guest_conductor(cid)
        override = (self._policies[cid].get(vmid) or {}).get("c_fleecing")
        return job_options.for_guest(vmid, str(guest.plan.storage), guest.plan.cadence, self._jobs[cid], all_vmids,
                                     override, guest.plan.fleecing)  # fmt: skip

    def notify_none(self, cid: int, cluster: Mapping[str, Any]) -> bool:
        asked = _versions.get(cid)
        if asked is None or self.now - asked[0] >= _VERSION_TTL:
            try:
                version = pve_tasks.pve_version(cluster)
            except Exception:
                version = None
            asked = (self.now, version)
            _versions[cid] = asked
        return asked[1] is not None and asked[1] >= (9, 0)

    def switch_reason(
        self, cid: int, node: str, host: str, *, hourly: bool = False, request_now: bool = False
    ) -> str | None:
        try:
            mode = db.get_conductor_cluster(cid).get("mode")
            pause, stopped, maintenance, clusters, nodes = _fresh_switches(self.now)
        except Exception:
            logger.exception("Conductor: switches unreadable; no backup started on cluster %s", cid)
            return RECHECK_FAILED
        if mode != MODE:
            return SWITCHED_OFF
        # D1: the exception; a request of run `now` is the other one (the only check it skips)
        if not request_now and not night_now(cid, self.now) and not (hourly and hourly_window_now(cid, self.now)):
            return OUTSIDE_NIGHT
        c_pause, c_stopped = clusters.get(cid, (None, False))
        held = [u for u in (pause, c_pause, nodes.get((cid, node)), maintenance.get(host)) if u and u > self.now]
        if stopped or c_stopped or held:
            return HELD_BY_SWITCH
        try:  # the cluster's maintenance window (a planned pause with a reason), read fresh as well
            window = observer.maintenance_now(cid, self.now)
        except Exception:
            logger.exception("Conductor: maintenance windows unreadable; no backup started on cluster %s", cid)
            return RECHECK_FAILED
        return CLUSTER_MAINTENANCE if window is not None else None

    # one start

    def check(
        self,
        action: Action,
        guest: Guest | None,
        vmid: int | None,
        cluster: Mapping[str, Any] | None,
        request: Mapping[str, Any] | None = None,
    ) -> str | None:
        cid, node = int(action.cluster_id or 0), action.node
        if guest is None or vmid is None or not guest.plan.storage:
            return NO_TARGET
        if (cid, vmid) in self.open_guests:
            return OWN_OPEN
        refused = _guest_refused.get((cid, vmid))
        if refused is not None and refused[0] > self.now:
            return GUEST_REFUSED
        if not _has_token(cluster):
            return NO_CONNECTION
        if _permission_held.get(cid, self.now) > self.now:
            return PERMISSION_HELD
        if (cid, node) in self.started_nodes:
            return GUARD_ONE_START
        resources = self.resources(cid, cluster)
        if resources is None:
            return RECHECK_FAILED
        live = resources.get(vmid)
        if live is None:
            return GUEST_GONE
        if str(live.get("node") or "") != node:
            return GUEST_MOVED
        if live.get("lock"):
            self.locked_too_long(cid, vmid, str(live.get("lock")), cluster)
            return GUEST_LOCKED
        _locked_since.pop((cid, vmid), None)
        if str(live.get("template") or "0") not in ("0", "", "False", "false"):
            return TEMPLATE
        if self.target_differs(cid, vmid, str(guest.plan.storage), set(resources)):
            return TARGET_DIFFERS
        running = self.node_running(cid, cluster, node)
        if running is None:
            return RECHECK_FAILED
        if any(str(t.get("type") or "vzdump") == "vzdump" for t in running):
            return NODE_BUSY
        host, store = action.ds
        writers = self.pbs_running(host)
        if writers is None:
            return RECHECK_FAILED
        ds = self.datastores.get(action.ds)
        verifying = any(t.get("kind") == "verify" and t.get("store") == store for t in writers)
        slots = backup_slots(ds, verifying) if ds is not None else 1  # (unknown datastore: the safe one)
        busy = sum(1 for t in writers if t.get("kind") == "backup" and t.get("store") == store)
        if busy + self.started_on.get(action.ds, 0) >= slots:
            return SLOT_FULL
        return self.switch_reason(
            cid,
            node,
            host,
            hourly=guest is not None and guest.plan.cadence == "hourly",
            request_now=request is not None and request["run"] == "now",
        )

    def due_anyway(self, guest: Guest) -> bool:
        """Whether the guest of a requested backup is due by the normal rules right now (stored with the own
        task: a failure is then the night's or slot's attempt like any other)."""
        cluster = next((c for c in self.obs.state.clusters if c.id == guest.cluster_id), None)
        if cluster is None or guest.target is None:
            return False
        snaps = self.obs.state.snaps.get(guest.target)
        return is_due(guest, snaps, cluster) and (in_night(cluster, self.obs.state.now) or hourly_due(guest, snaps))

    def start(self, action: Action) -> None:
        cid = int(action.cluster_id or 0)
        vmid = _vmid(action.group)
        guest = self.guests.get((cid, action.group))
        cluster = self.clusters.get(cid)
        request = None
        if action.reason == REQUESTED:  # read again: withdrawn, expired or served since the plan -> nothing
            request = backup_request.current(cid, vmid, self.now) if vmid is not None else None
            if request is None:
                self.rows.add(action, reason=REQUEST_GONE)
                return
        reason = self.check(action, guest, vmid, cluster, request)
        if reason is not None:
            held_task = _held_task.get(cid) if reason == PERMISSION_HELD else None
            self.rows.add(action, reason=reason, task_id=held_task)
            return
        assert guest is not None and vmid is not None and cluster is not None
        host, store = action.ds
        options = self.options(cid, vmid, guest, set(self._resources.get(cid) or {}))
        notify_none = self.notify_none(cid, cluster)
        try:
            task_id = db.record_own_backup(
                cluster_id=cid, node=action.node, vmid=vmid, pbs_host=host, store=store, ns=action.ns,
                grp=action.group, started_at=self.now, detail=STARTING,
                request_id=request["id"] if request else None,
                request_due=bool(request) and self.due_anyway(guest),
            )  # fmt: skip
            if request and not db.set_backup_request_task(request["id"], task_id, pbs_host=host, store=store,
                                                          ns=action.ns, grp=action.group):  # fmt: skip
                # withdrawn or expired while the start was checked: nothing is sent to PVE
                db.finish_own_task(task_id, ended_at=self.now, ok=False, detail=f"{NOT_STARTED}: {REQUEST_GONE}")
                self.rows.add(action, reason=REQUEST_GONE)
                return
        except db.OwnBackupOpen:
            self.rows.add(action, reason=OWN_OPEN)
            return
        except Exception:
            logger.exception("Conductor: the backup of guest %s could not be recorded; not started", vmid)
            self.rows.add(action, reason=RECHECK_FAILED)
            return
        self.started_nodes.add((cid, action.node))
        self.started_on[action.ds] = self.started_on.get(action.ds, 0) + 1
        self.open_guests.add((cid, vmid))
        try:
            upid = pve_write.start_vzdump(cluster, action.node, vmid, str(guest.plan.storage), options,
                                          notify_none=notify_none)  # fmt: skip
        except pve_write.NotStarted as exc:
            db.finish_own_task(
                task_id, ended_at=self.now, ok=False, detail=f"{NOT_STARTED}: {exc.detail}"[:_DETAIL_MAX]
            )
            logger.info("Conductor: PVE started no backup of guest %s on %s (%s)", vmid, action.node, exc.detail)
            self.rows.add(action, task_id=task_id, reason=NOT_STARTED_REASON)
            return
        except ValueError as exc:  # the writer refused: nothing sent
            db.finish_own_task(task_id, ended_at=self.now, ok=False, detail=f"refused: {exc}"[:_DETAIL_MAX])
            logger.error("Conductor: backup of guest %s refused by the writer: %s", vmid, exc)
            self.rows.add(action, task_id=task_id, reason=START_REFUSED)
            return
        except APIError as exc:
            if exc.status is None or exc.status >= 500:  # A5: no answer, or a server/proxy error (595/596):
                # PVE may have started it - settled by what its task list shows next
                db.note_own_task(task_id, UNKNOWN)
                logger.warning("Conductor: backup of guest %s on %s: no answer (%s); outcome unknown", vmid,
                               action.node, exc)  # fmt: skip
                self.rows.add(action, task_id=task_id, reason=OUTCOME_UNKNOWN)
                return
            # A1: any 4xx is systematic (a parameter, a right): the CLUSTER is held for an hour, one loud
            # notification, the guest's attempt is not counted (detail "not_started: ..."), the reason is kept.
            detail = f"HTTP {exc.status}: {pve_reason(exc)}"
            if exc.status == 403:
                readiness.reset()
            else:  # R3: this guest is left for the rest of the night (else it would hold the cluster every hour)
                cluster_row = next((c for c in self.obs.state.clusters if c.id == cid), None)
                until = (
                    cluster_row.night_end if cluster_row and cluster_row.night_end else self.now + timedelta(hours=12)
                )
                if until <= self.now:  # D1: refused in the day (an hourly run): left for the rest of the window
                    until = self.now + timedelta(hours=12) if cluster_row is None else _window_end(cid, self.now)
                _guest_refused[(cid, vmid)] = (until, detail[:_DETAIL_MAX])
            _permission_held[cid] = self.now + PERMISSION_HOLD
            _held_why[cid] = (self.now, detail[:_DETAIL_MAX])
            _held_task[cid] = task_id
            db.finish_own_task(
                task_id, ended_at=self.now, ok=False, detail=f"{NOT_STARTED}: refused by PVE, {detail}"[:_DETAIL_MAX]
            )
            logger.error(
                "Conductor: backup of guest %s refused by PVE (%s); cluster %s held for an hour", vmid, detail, cid
            )
            _notify("backup_refused", str(cluster.get("name") or cid), f"{self.now:%Y-%m-%d}", reason=detail[:300])
            self.rows.add(action, task_id=task_id, reason=START_REFUSED)
            return
        try:
            db.adopt_own_task(task_id, upid)
        except Exception:
            logger.error("Conductor: backup %s was STARTED but its UPID not stored; settled by the task list", upid,
                         exc_info=True)  # fmt: skip
        logger.info(
            "Conductor: backup of guest %s started on %s to %s (%s)", vmid, action.node, guest.plan.storage, upid
        )
        self.rows.add(action, seconds=dryrun.expected_seconds(action, self.obs.state, self.obs), upid=upid,
                      task_id=task_id)  # fmt: skip


def act(actions: list[Action], obs: Observation, now: datetime) -> None:
    """Carry out one tick's backup starts (see the module docstring). Never raises."""
    rows = _Rows(now)
    settled: set[tuple[int, int]] = set()
    try:
        _forget_held(now)
        settled = settle(now)
    except Exception:
        logger.exception("Conductor: settling own backups failed")
    backup_request.tend(obs.state, now, _clusters_or_none())  # after the settle: what the requests' backups did
    try:
        notify_state(obs, now)
    except Exception:
        logger.exception("Conductor: backup notifications failed")
    try:
        abort_on_stop(obs, now, rows)
    except Exception:
        logger.exception("Conductor: aborting own backups on stop failed")
    starts = [a for a in actions if a.kind == "start_backup" and a.ds and a.cluster_id is not None]
    if starts:
        try:
            run = _Run(obs, now, rows, settled)
        except Exception:
            logger.exception("Conductor: own backups unreadable; no backup started")
            run = None
        for action in starts if run is not None else ():
            try:
                run.start(action)
            except Exception:  # one start's failure never stops the others
                logger.exception("Conductor: backup of %s on %s failed", action.group, action.node)
    rows.write()
