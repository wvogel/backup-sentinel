"""Backup Sentinel's emergency backup jobs on PVE: a dead-man's switch for every cluster switched to `active` (stage 3).

While Backup Sentinel runs a cluster's backups itself, the cluster's own PVE backup jobs are disabled (the takeover).
So that a Backup Sentinel that dies does not leave the guests without backups, Backup Sentinel keeps ONE PVE backup job of its
own per target storage and cadence (`daily`, `weekly`): id `bs-emg-<d|w>-<sha1(storage)[:10]>`, comment `COMMENT`,
`mode=snapshot`, `remove=0` (pruning stays Backup Sentinel's), `repeat-missed=0`, the cluster's default fleecing (a
guest's or node's own fleecing cannot be expressed in a shared job: accepted), `notification-mode=
notification-system` (as on the real jobs, live facts; whether that reaches a person: fact 6, readiness asks).
Each guest is in the job of its ONE Backup Sentinel target: the default storage's daily job selects `all=1` and excludes
every guest not in it (no backup, templates, other target, weekly), every other job lists its guests (`vmid=`);
an empty list makes no job. Hourly guests are in the daily job (no hourly emergency job: accepted). The jobs carry
the `notes-template` and `performance` of the taken-over job of the same storage and cadence, nothing else of it.

The schedule is a DAY RANGE to the end of the month, `YYYY-MM-DD..<last> HH:MM` (weekly `<wkd> YYYY-MM-DD..<last>
HH:MM`), in the time zone of the cluster's first online node (`GET /nodes/{node}/time`, seen live). While
Backup Sentinel is alive `push` moves the start forward so the job never fires: at night (from `start + 2 h` to the
night's end) the daily job's fire time is `ceil_hour(now + 2 h)` (a Backup Sentinel dying at night is replaced about
2 hours later), in the day the next `start + 2 h` at or after `now + 2 h` - but when `now + 2 h` already lies in
the coming night, `ceil_hour(now + 2 h)` (deviation from the plan's text: otherwise a Backup Sentinel dying between
the backup day's start and the night window would leave that night uncovered). The weekly job fires on the
weekly day at `start + 2 h`. Each schedule text is checked with `GET /cluster/jobs/schedule-analyze` before it
is written: its first event must be the intended fire time (60 s slack), else nothing is written, a WARNING is
logged once a day and readiness says so. At most one schedule write per job per hour at night and per day
otherwise - and always when the written fire time is less than an hour ahead (so it never fires while Backup Sentinel
is alive). A daily job whose guests ALL have their own backup of this backup day (started at or after the day's
start, ended well) has nothing left to save that night: its fire time is the next evening's `start + 2 h`, not
two hours from now (2026-12-07: jobs that fired at 20:30 saved every guest a second time, two hours after
Backup Sentinel had). A schedule that cannot be moved (PVE refuses or does not confirm) is told at once
(`emergency_backup_not_moved`: which jobs, why, when they fire). Accepted limitations: the recurrence ends at the end of that calendar month; after Backup Sentinel's death
all nodes start their backups at the same time.

`push(now)` runs in every conductor tick (`app.web.sync.conductor_tick`, right after the emergency prune jobs,
in its own try) under the engine's advisory lock, for every `active` cluster not stopped (the global stop and
the cluster's stop skip it: the emergency jobs take over; pause pushes on) and every cluster with OPEN
`emergency_backup` takeover rows that is no longer active: while a hand-back left one of the cluster's PVE jobs
off (an open `pve_backup_job` row) its jobs are kept current (nothing created), else they are removed. Missing jobs are created
(remembered BEFORE the create), the guests/exclude/fleecing are updated when they differ, own jobs no longer
wanted are deleted (their rows closed). Errors are logged once per job per day; one cluster's failure never
stops another's. Only a job with OWN_JOB_PREFIX whose comment starts with the mark is Backup Sentinel's: anything else
is never written or deleted (the writer refuses as well).

`is_emergency_run(cluster_id, started)`: whether a finished scheduled run (id "", user root@pam) started within
10 minutes after a fire time of a schedule text Backup Sentinel wrote or found on its own job (remembered per job, also
the text a push overwrote): the observer then lets that node settle until the snapshots are listed.
"""

from __future__ import annotations

import calendar
import hashlib
import logging
import re
import threading
import time as _time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app import db
from app.config import DEFAULT_TIMEZONE
from app.services import error_state, pve_tasks
from app.services.api_client import APIError
from app.services.conductor import app_defaults, job_options, observer, page, pve_write
from app.services.conductor import settings as chain
from app.services.conductor.engine import CONDUCTOR_LOCK_ID
from app.services.conductor.settings import MARK

logger = logging.getLogger(__name__)

JOB_PREFIX = pve_write.OWN_JOB_PREFIX
COMMENT = f"{MARK} emergency backup - do not edit"  # ASCII only (PVE's comment field)
KIND = "emergency_backup"
OFFSET = timedelta(hours=2)
STALE_AFTER = timedelta(days=2)
LOCK_WAIT = 30.0
# A scheduled run that started this long after a fire time of an own job is that job's run.
RUN_SLACK = timedelta(minutes=10)
_CONFIRM_SLACK = timedelta(seconds=60)
_URGENT = timedelta(hours=1)  # a written fire time closer than this is pushed away whatever the write limit
_TEXT_KEEP = timedelta(days=3)
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_TEXT = re.compile(
    r"(?:(?P<wd>mon|tue|wed|thu|fri|sat|sun) )?(?P<y>\d{4})-(?P<mo>\d{2})-(?P<d>\d{2})\.\.(?P<d2>\d{2}) (?P<h>\d{2}):(?P<m>\d{2})"
)


@dataclass(frozen=True)
class EmGuest:
    vmid: int
    storage: str | None
    backup: bool
    template: bool
    cadence: str  # daily | weekly | hourly


@dataclass(frozen=True)
class WantedJob:
    job_id: str
    storage: str
    cadence: str  # daily | weekly
    all: bool
    vmids: tuple[int, ...]
    exclude: tuple[int, ...]
    fleecing: str  # "" = off, else the fleecing storage


@dataclass
class EnsureResult:
    created: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    # (job id, the schedule PVE still has, why) of every job whose schedule this push wanted to move and could not
    not_moved: list[tuple[str, str, str]] = field(default_factory=list)


@dataclass
class RemoveResult:
    removed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


# --- pure ----------------------------------------------------------------------------------------


def job_id(storage: str, cadence: str) -> str:
    return f"{JOB_PREFIX}{'w' if cadence == 'weekly' else 'd'}-{hashlib.sha1(storage.encode(), usedforsecurity=False).hexdigest()[:10]}"


def _cadence(guest: EmGuest) -> str:
    return "weekly" if guest.cadence == "weekly" else "daily"  # hourly guests: in the daily job (D4)


def wanted_jobs(guests: Iterable[EmGuest], default_storage: str | None, fleecing: str) -> list[WantedJob]:
    """The emergency jobs a cluster needs (see the module docstring)."""
    guests = sorted(guests, key=lambda g: g.vmid)
    covered = [g for g in guests if g.backup and not g.template and g.storage]
    by_job: dict[tuple[str, str], list[int]] = {}
    for g in covered:
        by_job.setdefault((str(g.storage), _cadence(g)), []).append(g.vmid)
    out = []
    for (storage, cadence), vmids in sorted(by_job.items()):
        if storage == default_storage and cadence == "daily":
            inside = set(vmids)
            exclude = tuple(g.vmid for g in guests if g.vmid not in inside)
            out.append(WantedJob(job_id(storage, cadence), storage, cadence, True, (), exclude, fleecing or ""))
        elif vmids:
            out.append(WantedJob(job_id(storage, cadence), storage, cadence, False, tuple(vmids), (), fleecing or ""))
    return sorted(out, key=lambda w: w.job_id)


def _plus(t: time, delta: timedelta) -> time:
    return (datetime(2000, 1, 1, t.hour, t.minute) + delta).time()


def _in_night(local: datetime, night_start: time, night_end: time) -> bool:
    now = local.time()
    if night_start <= night_end:
        return night_start <= now < night_end
    return now >= night_start or now < night_end


def _ceil_hour(local: datetime) -> datetime:
    whole = local.replace(minute=0, second=0, microsecond=0)
    return whole if whole == local else whole + timedelta(hours=1)


def _wall(day: Any, at: time, tz: ZoneInfo) -> datetime:
    return datetime.combine(day, at, tz)


def fire_time(
    cadence: str, now: datetime, tz: ZoneInfo, start: time, night_end: time, weekly_day: int, *, done: bool = False
) -> datetime:
    """When the job is to fire if Backup Sentinel stops pushing now (UTC; wall clock in `tz`, see the module docstring).
    `done`: every guest of the (daily) job has its backup of this backup day already - nothing is left for the
    job to save this night, so it waits for the next evening."""
    local = now.astimezone(tz)
    earliest = local + OFFSET
    fire_at = _plus(start, OFFSET)
    if cadence == "weekly":
        day = earliest.date()
        for _ in range(15):
            candidate = _wall(day, fire_at, tz)
            if day.weekday() == weekly_day and candidate >= earliest:
                return candidate.astimezone(UTC)
            day += timedelta(days=1)
        raise AssertionError("no weekly day within two weeks")
    candidate = _ceil_hour(earliest)
    if not done and _in_night(candidate, fire_at, night_end):  # at night, or the coming night: ~2 h from now
        return candidate.astimezone(UTC)
    day = earliest.date()
    while _wall(day, fire_at, tz) < earliest:
        day += timedelta(days=1)
    return _wall(day, fire_at, tz).astimezone(UTC)


def schedule_text(cadence: str, fire: datetime, tz: ZoneInfo) -> str:
    """`YYYY-MM-DD..<last day of the month> HH:MM` (weekly with the weekday first), in `tz`."""
    local = fire.astimezone(tz)
    last = calendar.monthrange(local.year, local.month)[1]
    text = f"{local:%Y-%m-%d}..{last:02d} {local:%H:%M}"
    return f"{_WEEKDAYS[local.weekday()]} {text}" if cadence == "weekly" else text


def occurrences(text: str, tz: ZoneInfo) -> list[datetime]:
    """The fire times (UTC) of a schedule text of the forms Backup Sentinel writes; [] for any other text."""
    found = _TEXT.fullmatch(str(text or "").strip())
    if not found:
        return []
    parts = found.groupdict()
    year, month = int(parts["y"]), int(parts["mo"])
    at = time(int(parts["h"]), int(parts["m"]))
    out = []
    for day in range(int(parts["d"]), int(parts["d2"]) + 1):
        try:
            when = datetime(year, month, day, at.hour, at.minute, tzinfo=tz)
        except ValueError:
            continue
        if parts["wd"] and _WEEKDAYS[when.weekday()] != parts["wd"]:
            continue
        out.append(when.astimezone(UTC))
    return out


CARRIED_KEYS = ("notes-template", "performance")  # what `job_spec` takes over from a former PVE job


def job_spec(w: WantedJob, schedule: str, carried: Mapping[str, Any] | None = None) -> dict[str, str]:
    """The properties of the job as Backup Sentinel creates it (`carried`: the taken-over job it stands in for)."""
    spec = {
        "storage": w.storage,
        "schedule": schedule,
        "mode": "snapshot",
        "remove": "0",
        "repeat-missed": "0",
        "notification-mode": "notification-system",
        "comment": COMMENT,
        "enabled": "1",
        "fleecing": job_options.sentinel_fleecing(w.fleecing) or "0",
    }
    if w.all:
        spec["all"] = "1"
        if w.exclude:
            spec["exclude"] = ",".join(str(v) for v in w.exclude)
    else:
        spec["vmid"] = ",".join(str(v) for v in w.vmids)
    spec["notes-template"] = job_options.DEFAULT_NOTES  # never a snapshot without the guest's name
    if carried:
        notes = carried.get("notes-template")
        if isinstance(notes, str) and notes and "\n" not in notes and len(notes) <= 1024:
            spec["notes-template"] = notes
        performance = job_options.performance_text(carried.get("performance"))
        if performance:
            spec["performance"] = performance
    return spec


def _selection(config: Mapping[str, Any]) -> dict[str, str]:
    """What of a job's guests/fleecing the push keeps current, as text."""
    fleecing = job_options.fleecing_text(config.get("fleecing")) or "0"
    out = {"fleecing": fleecing}
    if str(config.get("all", 0)) in ("1", "true", "True"):
        out["all"] = "1"
        out["exclude"] = ",".join(str(v) for v in sorted(_ids(config.get("exclude"))))
    else:
        out["vmid"] = ",".join(str(v) for v in sorted(_ids(config.get("vmid"))))
    return out


def selection_changes(have: Mapping[str, str], want: Mapping[str, str]) -> tuple[dict[str, str], list[str]]:
    """(properties to set, properties to delete) that turn a job's guests/fleecing `have` into `want`."""
    changes = {k: v for k, v in want.items() if v and have.get(k) != v}
    delete = {k for k, v in want.items() if not v and have.get(k)}
    if "all" in have and "all" not in want:  # all + exclude -> a vmid list
        changes["all"] = "0"
        if have.get("exclude"):
            delete.add("exclude")
    if "vmid" in have and "vmid" not in want and have.get("vmid"):  # a vmid list -> all + exclude
        delete.add("vmid")
    return changes, sorted(delete)


def _ids(text: Any) -> set[int]:
    return {int(p) for p in str(text or "").split(",") if p.strip().isdigit()}


# --- memory --------------------------------------------------------------------------------------

_lock = threading.Lock()
_mem = threading.Lock()
# (cluster id, job id) -> (when the schedule was written, the text, its fire time)
_written: dict[tuple[int, str], tuple[datetime, str, datetime]] = {}
# (cluster id, job id) -> {schedule text: when last seen/written} (also a text a push overwrote)
_texts: dict[tuple[int, str], dict[str, datetime]] = {}
_unconfirmed: dict[tuple[int, str], str] = {}  # (cluster id, job id) -> the text PVE did not confirm
_zones: dict[int, tuple[datetime, ZoneInfo]] = {}
_warned: dict[tuple, datetime] = {}


def reset() -> None:
    with _mem:
        for memo in (_written, _texts, _unconfirmed, _zones, _warned):
            memo.clear()


def _warn(key: tuple, message: str, now: datetime) -> None:
    with _mem:
        last = _warned.get(key)
        if last is not None and now - last < timedelta(days=1):
            return
        _warned[key] = now
    logger.warning("Conductor: %s", message)


def _remember_text(cid: int, jid: str, text: str, at: datetime) -> None:
    if not text:
        return
    with _mem:
        texts = _texts.setdefault((cid, jid), {})
        texts[text] = at
        for old in [t for t, seen in texts.items() if at - seen > _TEXT_KEEP]:
            del texts[old]


def last_schedule(cluster_id: int, job_id: str) -> str:
    """The schedule text last seen on (or written to) an own job, "" before the first tick after a start
    (the page's list of emergency jobs)."""
    with _mem:
        texts = _texts.get((cluster_id, job_id)) or {}
        return max(texts, key=lambda text: texts[text]) if texts else ""


def unconfirmed(cluster_id: int) -> dict[str, str]:
    """job id -> the schedule text PVE did not confirm (readiness)."""
    with _mem:
        return {jid: text for (cid, jid), text in _unconfirmed.items() if cid == cluster_id}


# --- reading ---------------------------------------------------------------------------------------


@dataclass
class _Cluster:
    id: int
    row: Mapping[str, Any]
    mode: str
    tz: ZoneInfo
    start: time
    night_end: time
    weekly_day: int
    wanted: list[WantedJob]
    carried: dict[tuple[str, str], Mapping[str, Any]]
    own: bool = False  # the hand-back is closed ("Kein Zurück"): nothing of a former PVE job is kept
    covered: frozenset[int] = frozenset()  # the guests the emergency jobs back up (for an `all` job's guests)
    saved: frozenset[int] = frozenset()  # the guests with a successful own backup started in this backup day


def _time_of(value: Any) -> time:
    if isinstance(value, time):
        return value
    hour, _, minute = str(value).partition(":")
    return time(int(hour), int(minute[:2] or 0))


def _zone(cid: int, row: Mapping[str, Any], now: datetime) -> ZoneInfo:
    """The time zone of the cluster's first online node, asked once a day (else the app's)."""
    with _mem:
        hit = _zones.get(cid)
    if hit is not None and now - hit[0] < timedelta(days=1):
        return hit[1]
    zone = ZoneInfo(DEFAULT_TIMEZONE)
    for node in db.list_nodes(cid):
        if node["status"] != "online":
            continue
        try:
            name = pve_tasks.node_timezone(row, node["name"])
            if name:
                zone = ZoneInfo(name)
        except Exception as exc:
            logger.debug("time zone of %s unreadable: %s", node["name"], exc)
        break
    with _mem:
        _zones[cid] = (now, zone)
    return zone


def guests_of(cid: int, settings: Mapping[str, Any]) -> list[EmGuest]:
    vm_rows = db.list_cluster_guests(cid)
    plans, _targets = page.load_plans(cid, vm_rows, settings)
    out = []
    for vm in vm_rows:
        plan = plans.get(vm["vmid"])
        if plan is None:
            continue
        backup = plan.backup and not plan.problem and not vm.get("gone")  # gone from PVE: no backup to cover
        out.append(EmGuest(vm["vmid"], plan.storage, backup, bool(vm.get("is_template")),
                           plan.cadence))  # fmt: skip
    return out


def carried_from(jobs: Iterable[Mapping[str, Any]]) -> dict[tuple[str, str], Mapping[str, Any]]:
    """(storage, cadence) -> the job of that storage and cadence with the lowest id."""
    out: dict[tuple[str, str], Mapping[str, Any]] = {}
    for job in sorted(jobs, key=lambda j: str(j.get("id") or "")):
        out.setdefault((str(job.get("storage") or ""), job_options.job_cadence(job)), job)
    return out


def _carried(cid: int) -> dict[tuple[str, str], Mapping[str, Any]]:
    """The taken-over jobs (their configs as remembered), as `carried_from`."""
    return carried_from(dict(r["original"] or {}) for r in db.list_cluster_takeover(cid, kind="pve_backup_job"))


def _load(cid: int, now: datetime, jobs: Iterable[Mapping[str, Any]] | None = None) -> _Cluster | None:
    row = next((c for c in db.list_clusters() if c["id"] == cid), None)
    if row is None or not (row.get("api_user") and row.get("token_id") and row.get("token_secret")):
        return None
    stored = db.get_conductor_cluster(cid)
    app = app_defaults.load()
    settings = {**stored, **{f: chain.resolve_cluster_value(f, stored, app).value
                             for f in ("start_time", "night_end", "weekly_day")}}  # fmt: skip
    guests = guests_of(cid, settings)
    wanted = wanted_jobs(guests, stored.get("default_storage"), stored.get("default_fleecing") or "")
    tz, start = _zone(cid, row, now), _time_of(settings["start_time"])
    return _Cluster(cid, row, stored.get("mode") or "off", tz, start,
                    _time_of(settings["night_end"]), int(settings["weekly_day"]), wanted,
                    carried_from(jobs) if jobs is not None else _carried(cid),
                    bool(stored.get("no_return_at")),
                    frozenset(g.vmid for g in guests if g.backup and not g.template and g.storage),
                    _saved(cid, observer.day_start(now, tz, start)))  # fmt: skip


def _saved(cid: int, since: datetime) -> frozenset[int]:
    """The guests whose own backup started at or after `since` (the backup day's start) and ended well."""
    return frozenset(
        int(r["vmid"])
        for r in db.list_own_backups(since, cid)
        if r.get("ok") is True and r.get("vmid") is not None and r["started_at"] >= since
    )


def _done(c: _Cluster, w: WantedJob) -> bool:
    """Whether every guest of the daily job `w` has its backup of this backup day (then it waits for the next
    evening). Never for a weekly job, and never without guests."""
    if w.cadence != "daily":
        return False
    guests = (c.covered - set(w.exclude)) if w.all else set(w.vmids)
    return bool(guests) and guests <= c.saved


def wanted_for(cluster_id: int, now: datetime) -> list[WantedJob]:
    """The emergency jobs the cluster needs (readiness, the takeover preview)."""
    c = _load(cluster_id, now)
    return c.wanted if c is not None else []


def _own_jobs(row: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(j.get("id")): j for j in pve_tasks.backup_jobs(row) if pve_write.is_own_job(j)}


# --- writing ---------------------------------------------------------------------------------------


def _night(c: _Cluster, now: datetime) -> bool:
    return _in_night(now.astimezone(c.tz), _plus(c.start, OFFSET), c.night_end)


def _schedule_due(c: _Cluster, jid: str, fire: datetime, now: datetime) -> bool:
    with _mem:
        last = _written.get((c.id, jid))
    if last is None:
        return True
    written_at, _text, written_fire = last
    if written_fire - now < _URGENT:
        return True
    if written_fire == fire:
        return False
    return now - written_at >= (timedelta(hours=1) if _night(c, now) else timedelta(days=1))


def _confirmed(c: _Cluster, jid: str, text: str, fire: datetime, now: datetime) -> bool:
    try:
        events = pve_tasks.schedule_events(c.row, text, now, iterations=1)
    except APIError as exc:
        events = []
        reason = f"PVE refused the schedule {text!r}: {exc}"
    else:
        reason = f"PVE computes {events[0] if events else 'no event'} for {text!r}, not {fire}"
    if events and abs(events[0] - fire) <= _CONFIRM_SLACK:
        with _mem:
            _unconfirmed.pop((c.id, jid), None)
        return True
    with _mem:
        _unconfirmed[(c.id, jid)] = text
    _warn(("unconfirmed", c.id, jid), f"emergency backup job {jid}: {reason}; nothing written", now)
    return False


def _remember_written(c: _Cluster, jid: str, text: str, fire: datetime, now: datetime) -> None:
    with _mem:
        _written[(c.id, jid)] = (now, text, fire)
    _remember_text(c.id, jid, text, now)


def _apply(c: _Cluster, w: WantedJob, live: Mapping[str, Any] | None, now: datetime, result: EnsureResult) -> None:
    fire = fire_time(w.cadence, now, c.tz, c.start, c.night_end, c.weekly_day, done=_done(c, w))
    text = schedule_text(w.cadence, fire, c.tz)
    if live is None:
        if not _confirmed(c, w.job_id, text, fire, now):
            result.failed.append(w.job_id)
            return
        if not any(r["job_id"] == w.job_id for r in db.list_cluster_takeover(c.id, kind=KIND)):
            db.remember_cluster_takeover(c.id, KIND, w.job_id, {"storage": w.storage, "cadence": w.cadence}, now)
        pve_write.create_own_backup_job(c.row, w.job_id, job_spec(w, text, c.carried.get((w.storage, w.cadence))))
        _remember_written(c, w.job_id, text, fire, now)
        result.created.append(w.job_id)
        return
    _remember_text(c.id, w.job_id, str(live.get("schedule") or ""), now)  # the text this push may overwrite
    # The schedule FIRST: it is what keeps the job from firing while Backup Sentinel is alive. Nothing else this push
    # wants to change on the job may stand in its way (2026-12-07: PVE refused the notes template of v4.20.1 on
    # every job, the push ended there each minute, and at 20:00 every emergency job fired).
    _push_schedule(c, w, live, text, fire, now, result)
    changes, delete = selection_changes(_selection(live), _selection(job_spec(w, text)))
    notes = str(live.get("notes-template") or "")
    if c.own:  # what the job once took over from a former PVE job goes: as a job Backup Sentinel creates
        if live.get("performance") not in (None, ""):
            delete = sorted({*delete, "performance"})
        if notes != job_options.DEFAULT_NOTES:
            changes = {**changes, "notes-template": job_options.DEFAULT_NOTES}
    elif not notes:  # a job made before v4.20.1 without one: never a snapshot without the guest's name
        changes = {
            **changes,
            "notes-template": job_spec(w, text, c.carried.get((w.storage, w.cadence)))["notes-template"],
        }
    if "notes-template" in changes:
        # PVE checks the request, not the stored job: `notes-template` requires `storage` in the same call.
        changes = {"storage": w.storage, **changes}
    if changes or delete:
        pve_write.update_own_backup_job(c.row, w.job_id, changes, delete=delete)


def _push_schedule(
    c: _Cluster, w: WantedJob, live: Mapping[str, Any], text: str, fire: datetime, now: datetime, result: EnsureResult
) -> None:
    if str(live.get("schedule") or "") == text:
        with _mem:
            if (c.id, w.job_id) not in _written:
                _written[(c.id, w.job_id)] = (now, text, fire)
        return
    if not _schedule_due(c, w.job_id, fire, now):
        return
    have = str(live.get("schedule") or "")
    if not _confirmed(c, w.job_id, text, fire, now):
        result.failed.append(w.job_id)
        result.not_moved.append((w.job_id, have, f"PVE does not confirm the schedule {text!r}"))
        return
    try:
        pve_write.update_own_backup_job(c.row, w.job_id, {"schedule": text})
    except (APIError, ValueError) as exc:
        result.not_moved.append((w.job_id, have, str(exc)))
        raise
    _remember_written(c, w.job_id, text, fire, now)


SOON = timedelta(hours=2)


def _alarm_not_moved(c: _Cluster, not_moved: list[tuple[str, str, str]], now: datetime) -> None:
    """A schedule that could not be moved: the job fires at the time PVE still has although Backup Sentinel is
    alive. Told at once (once per cluster and fire time), and once more when that time is less than SOON away."""
    from app.services import notifications

    fires = [min((f for f in occurrences(text, c.tz) if f > now), default=None) for _jid, text, _why in not_moved]
    first = min((f for f in fires if f is not None), default=None)
    when = f"{first.astimezone(c.tz):%Y-%m-%d %H:%M}" if first is not None else "?"
    soon = first is not None and first - now < SOON
    try:
        notifications.notify_conductor(
            "emergency_backup_not_moved",
            f"{c.row.get('name') or c.id}",
            f"{when}{' !' if soon else ''}",
            jobs=", ".join(sorted(j for j, _t, _w in not_moved)),
            when=when,
            why=not_moved[0][2][:300],
        )
    except Exception:
        logger.exception("Conductor: notification emergency_backup_not_moved failed")


def _sync(c: _Cluster, now: datetime, *, create: bool) -> EnsureResult:
    """Bring the cluster's own emergency jobs in line with what it needs (one job's failure: the next goes on)."""
    result = EnsureResult()
    live = _own_jobs(c.row)
    for w in c.wanted:
        if w.job_id not in live and not create:
            continue
        try:
            _apply(c, w, live.get(w.job_id), now, result)
        except (APIError, ValueError) as exc:
            result.failed.append(w.job_id)
            _warn(("job", c.id, w.job_id), f"emergency backup job {w.job_id} of cluster {c.id}: {exc}", now)
    if result.not_moved:
        _alarm_not_moved(c, result.not_moved, now)
        # ... and on every page until the schedules can be written again
        fires = [
            min((f for f in occurrences(text, c.tz) if f > now), default=None) for _j, text, _w in result.not_moved
        ]
        error_state.report(
            ("emergency_backup_not_moved", c.id),
            "emergency_backup_not_moved",
            f"/clusters/{c.row['slug']}" if c.row.get("slug") else "/",
            cluster=str(c.row.get("name") or c.id),
            jobs=", ".join(sorted(j for j, _t, _w in result.not_moved)),
            when=min((f for f in fires if f is not None), default=None),
            why=error_state.short(result.not_moved[0][2]),
        )
    else:
        error_state.resolve(("emergency_backup_not_moved", c.id))
    wanted = {w.job_id for w in c.wanted}
    for jid in sorted(set(live) - wanted):
        try:
            pve_write.delete_own_backup_job(c.row, jid)
        except (APIError, ValueError) as exc:
            _warn(("delete", c.id, jid), f"emergency backup job {jid} of cluster {c.id} not deleted: {exc}", now)
            continue
        _close(c.id, [jid], now)
    _close(c.id, [r["job_id"] for r in db.list_cluster_takeover(c.id, kind=KIND)
                  if r["job_id"] not in wanted and r["job_id"] not in live], now)  # fmt: skip
    return result


def _keep(c: _Cluster, now: datetime) -> None:
    """R5: a hand-back left PVE jobs off. An emergency job whose guests are ALL covered by an enabled PVE job again
    is kept from firing; any other is no longer pushed (it fires and backs its guests up: nobody else does) and
    one notification a day names the jobs still off."""
    from app.services import notifications

    jobs = pve_tasks.backup_jobs(c.row)
    live = {str(j.get("id")): j for j in jobs if pve_write.is_own_job(j)}
    covering = [j for j in jobs if not pve_write.is_own_job(j) and job_options.covers_enabled(j)]
    vmids = {g.vmid for g in guests_of(c.id, db.get_conductor_cluster(c.id))}
    firing = []
    for w in c.wanted:
        if w.job_id not in live:
            continue
        guests = set(w.vmids) if not w.all else vmids - set(w.exclude)
        if all(any(job_options.covers(j, v, vmids) for j in covering) for v in guests):
            try:
                _apply(c, w, live[w.job_id], now, EnsureResult())
            except (APIError, ValueError) as exc:
                _warn(("job", c.id, w.job_id), f"emergency backup job {w.job_id} of cluster {c.id}: {exc}", now)
        else:
            firing.append(w.job_id)
    if firing:
        off = sorted(r["job_id"] for r in db.list_cluster_takeover(c.id, kind="pve_backup_job"))
        _warn(("firing", c.id), f"cluster {c.id}: PVE jobs still off ({', '.join(off)}); emergency jobs left to fire:"
              f" {', '.join(firing)}", now)  # fmt: skip
        try:
            notifications.notify_conductor("emergency_backup_firing", f"{c.row.get('name') or c.id}", f"{now:%Y-%m-%d}",
                                           jobs=", ".join(off), emergency=", ".join(firing))  # fmt: skip
        except Exception:
            logger.exception("Conductor: notification emergency_backup_firing failed")


def _close(cid: int, ids: Iterable[str], now: datetime) -> None:
    ids = set(ids)
    for row in db.list_cluster_takeover(cid, kind=KIND):
        if row["job_id"] in ids:
            db.mark_restored(row["id"], now)


def _remove(cid: int, now: datetime) -> RemoveResult:
    result = RemoveResult()
    row = next((c for c in db.list_clusters() if c["id"] == cid), None)
    remembered = [r["job_id"] for r in db.list_cluster_takeover(cid, kind=KIND)]
    if row is None or not (row.get("api_user") and row.get("token_id") and row.get("token_secret")):
        result.failed = remembered
        return result
    try:
        live = _own_jobs(row)
    except APIError as exc:
        _warn(("remove", cid), f"emergency backup jobs of cluster {cid} unreadable: {exc}", now)
        result.failed = remembered
        return result
    for jid in sorted(live):
        try:
            pve_write.delete_own_backup_job(row, jid)
        except (APIError, ValueError) as exc:
            result.failed.append(jid)
            _warn(("delete", cid, jid), f"emergency backup job {jid} of cluster {cid} not deleted: {exc}", now)
            continue
        result.removed.append(jid)
    _close(cid, [j for j in remembered if j not in result.failed], now)
    with _mem:
        for key in [k for k in _written if k[0] == cid]:
            del _written[key]
    return result


# --- the entry points ------------------------------------------------------------------------------


def _targets(now: datetime) -> list[tuple[int, str]]:
    """(cluster id, what): "push" an active cluster not stopped (create what is missing); for a cluster no longer
    active with open emergency rows "keep" (a hand-back left a PVE job off: its jobs are kept current, nothing
    created) or "remove" (nothing else open: they go)."""
    _pause, global_stop, _maint = observer._switches(now)
    stops, _nodes = observer.cluster_switches(now)
    out = []
    for s in db.list_conductor_clusters():
        cid = s["cluster_id"]
        stopped = global_stop or stops.get(cid, (None, False))[1]
        if s["mode"] == "active":
            if not stopped:
                out.append((cid, "push"))
        elif db.list_cluster_takeover(cid, kind=KIND):
            if not db.list_cluster_takeover(cid, kind="pve_backup_job"):
                out.append((cid, "remove"))
            elif not stopped:
                out.append((cid, "keep"))
    return out


def push(now: datetime) -> None:
    """Keep every active cluster's emergency backup jobs current and ahead (see the module docstring). Never raises
    for a cluster; one push at a time, under the engine's advisory lock (a busy tick: skipped this time)."""
    with _lock:
        targets = _targets(now)
        if not targets:
            return
        with db.advisory_lock(CONDUCTOR_LOCK_ID) as lock:
            if not lock.acquired:
                return
            for cid, what in targets:
                try:
                    if what == "remove":
                        _remove(cid, now)
                        continue
                    c = _load(cid, now)
                    if c is None:
                        _warn(
                            ("cluster", cid), f"cluster {cid} has no connection; emergency backup jobs not pushed", now
                        )
                        continue
                    if what == "keep":
                        _keep(c, now)
                    else:
                        _sync(c, now, create=True)
                except Exception as exc:
                    _warn(("cluster", cid), f"emergency backup jobs of cluster {cid} failed: {exc}", now)


def _locked(work: Any, what: str, cid: int) -> Any:
    deadline = _time.monotonic() + LOCK_WAIT
    if not _lock.acquire(timeout=LOCK_WAIT):
        logger.warning("Conductor: %s of cluster %s not done: another emergency push is running", what, cid)
        return None
    try:
        with db.advisory_lock(CONDUCTOR_LOCK_ID, wait=max(0.0, deadline - _time.monotonic())) as lock:
            if not lock.acquired:
                logger.warning("Conductor: %s of cluster %s not done: the tick lock is busy", what, cid)
                return None
            return work()
    finally:
        _lock.release()


def ensure(
    cluster_id: int, now: datetime, *, locked: bool = False, jobs: Iterable[Mapping[str, Any]] | None = None
) -> EnsureResult:
    """Create every emergency job the cluster needs and push its schedule (the takeover, BEFORE any job of the
    cluster is disabled). `failed`: the wanted jobs that do not exist with a confirmed schedule afterwards. With
    `locked` the caller holds the engine's advisory lock already. `jobs`: the cluster's jobs the takeover is about
    to switch off (their notes template and performance are carried; before the takeover no row remembers them)."""

    def work() -> EnsureResult:
        c = _load(cluster_id, now, jobs)
        if c is None:
            return EnsureResult(failed=["no_connection"])
        return _sync(c, now, create=True)

    try:
        result = work() if locked else _locked(work, "creating the emergency backup jobs", cluster_id)
    except Exception as exc:
        logger.exception("Conductor: creating the emergency backup jobs of cluster %s failed", cluster_id)
        return EnsureResult(failed=[f"error: {exc}"])
    return result if result is not None else EnsureResult(failed=["tick_busy"])


def remove(cluster_id: int, *, locked: bool = False) -> RemoveResult:
    """Delete Backup Sentinel's own emergency jobs of the cluster (the hand-back) and close their rows; only own jobs."""
    now = datetime.now(UTC)
    try:
        result = _remove(cluster_id, now) if locked else _locked(lambda: _remove(cluster_id, now), "removing the"
                                                                 " emergency backup jobs", cluster_id)  # fmt: skip
    except Exception as exc:
        logger.exception("Conductor: removing the emergency backup jobs of cluster %s failed", cluster_id)
        return RemoveResult(failed=[f"error: {exc}"])
    return result if result is not None else RemoveResult(failed=["tick_busy"])


def stale(cluster_id: int, now: datetime) -> list[str]:
    """Own emergency jobs (open rows) whose schedule was last pushed more than STALE_AFTER ago (or never, when
    the row is that old)."""
    out = []
    for row in db.list_cluster_takeover(cluster_id, kind=KIND):
        with _mem:
            last = _written.get((cluster_id, row["job_id"]))
        when = last[0] if last is not None else row["taken_at"]
        if now - when > STALE_AFTER:
            out.append(row["job_id"])
    return out


def is_emergency_run(cluster_id: int, started: datetime) -> bool:
    """Whether a scheduled run that started at `started` is one of Backup Sentinel's own emergency jobs firing (see the
    module docstring)."""
    with _mem:
        texts = [(jid, text) for (cid, jid), seen in _texts.items() if cid == cluster_id for text in seen]
        zone = _zones.get(cluster_id, (None, ZoneInfo(DEFAULT_TIMEZONE)))[1]
    for _jid, text in texts:
        for fire in occurrences(text, zone):
            if fire <= started <= fire + RUN_SLACK:
                return True
    return False


def fired_runs(cluster_id: int, since: datetime) -> list[dict[str, Any]]:
    """The finished scheduled runs (id "", user root@pam) on the cluster's nodes since `since` that are an own
    emergency job firing: the "emergency operation" evidence (notified once per run)."""
    row = next((c for c in db.list_clusters() if c["id"] == cluster_id), None)
    if row is None:
        return []
    out = []
    for node in db.list_nodes(cluster_id):
        if node["status"] != "online":
            continue
        try:
            runs = pve_tasks.node_tasks(row, node["name"], running=False, since=since)
        except Exception as exc:
            logger.debug("finished backups of %s unreadable: %s", node["name"], exc)
            continue
        for run in runs:
            if str(run.get("id") or "") or run.get("user") != "root@pam" or not run.get("endtime"):
                continue
            started = datetime.fromtimestamp(int(run.get("starttime") or 0), UTC)
            if is_emergency_run(cluster_id, started):
                out.append({**run, "node": node["name"], "started": started,
                            "ended": datetime.fromtimestamp(int(run["endtime"]), UTC)})  # fmt: skip
    return out
