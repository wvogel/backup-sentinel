"""Sentinel's emergency prune jobs: a dead-man's switch on every datastore it conducts (`active`).

For each namespace of such a datastore Sentinel creates and owns ONE PBS prune job (`job_id(store, ns)`,
comment `COMMENT`, `max-depth` 0: that namespace only, never a child). Its schedule is a calendar DATE,
`YYYY-MM-DD 03:00`, the first 03:00 at least 7 days after Sentinel's last sign of life (`schedule`); while
Sentinel is alive `push` moves it forward once a day, so it never fires. When Sentinel is gone, it fires
after 7 days so the datastore does not fill up.

Accepted limitations:
- the job fires ONCE, 7 days after the last sign of life, not daily (A5: no single calendar expression
  says "from a date, then daily", and a later push needs Sentinel);
- a PBS calendar event carries no timezone: PBS reads it in its own zone. Sentinel asks the PBS for it once a
  day (`GET /nodes/localhost/time`) and computes date and 03:00 in that zone: then the job never fires earlier
  than 7 days after the last push. When the zone cannot be read the app's zone (`DEFAULT_TIMEZONE`) is used;
  the error is then at most the offset between the two zones.

What the job keeps is built from the OBSERVER's own per-group resolution (`observer._retention`, the same
inputs): every group listed in the namespace, every guest's group and offsite copy there, and one stand-in for
groups that do not exist yet (the namespace's default). A guest that cannot be placed counts only in the
namespaces its own cluster can write into (`observer._retention_guests`). If any of them gets NO retention for a lasting reason
(do not prune, no retention row on an active datastore, a guest that cannot be placed, conflicting claims, an
invalid retention) the namespace gets NO job - a namespace-wide job would prune exactly the groups Sentinel
deliberately never prunes - and an existing one is deleted. Otherwise keep = per option the maximum over those
retentions (`keep_for`) - unless that maximum could delete more than some group's own retention (`mixed`: PBS's
prune is not monotone), then the namespace gets no job either (reason "mixed_retention"). Only a passing read failure (the inputs unreadable this round: a cluster's guests,
the database) keeps an existing job with its old keep, and its schedule is still pushed. `uncovered` lists the
namespaces without a job and why (readiness shows them).

`push(now)` runs at the start of every conductor tick (`app.web.sync.conductor_tick`, before the engine, in
its own try), under the engine's advisory lock. It decides from what is known without asking the PBS - the
in-memory record of its own writes and the stored job configurations of the hourly sync (a stored row that
changed since Sentinel's write is newer and wins) - and reads the PBS's prune jobs only for a datastore where
something is to be written. At most one schedule write per job per day; a keep change is written when it
differs. Pushed are the active datastores and every datastore with OPEN emergency rows (a hand-back that did
not complete, a failed removal, a takeover that stopped after creating jobs): there the existing jobs are kept
current by the same rules, nothing new is created. Under the GLOBAL STOP switch nothing is pushed (the
emergency jobs take over; a removal left over from a hand-back is still retried; the stop is read again before
each job's write, so one set during a push holds the rest); under pause and PBS maintenance pushing goes on. Errors are logged once per job per
day (WARNING); a datastore whose PBS failed is retried after `RETRY_AFTER`; a refusal because the PBS's
configuration digest changed is not retried in the same tick. A job whose last push lies more than 2 days back
(`stale`) raises one notification per job and day and a ✗ row in readiness.

A job is Sentinel's only when its id is one of `job_ids(store, ns)`, its comment starts with the mark AND its
`store` and `ns` are the ones its id stands for; anything else is foreign (never written, never deleted;
readiness lists it as a foreign duty) and a job with the next id of the namespace is created instead.

The takeover calls `ensure` right after the switch to active; the hand-back calls `remove` once nothing else is
open. Both wait at most `LOCK_WAIT` in total for this process's lock and the engine's advisory lock (so a push
cannot recreate a job just removed) and return False when they could not act. A datastore that is no longer
active and has no other takeover row open, but still emergency rows, gets its jobs removed by the push itself,
each tick until it works (per-datastore back-off, one WARNING a day). While that fails they are NOT pushed any
more: each failed removal holds the datastore for `RETRY_AFTER`, and the push of a held datastore waits as well,
so the jobs keep their last schedule and fire at most 7 days after their last successful push (deliberate: a
datastore Sentinel no longer conducts falls back to the dead-man's switch rather than being pushed forever). A
remembered job that is gone on the PBS where nothing may be created closes its row. Which jobs Sentinel created
is remembered in `conductor_takeover` (kind `emergency_prune`).

Return from an emergency (`fired_since`, `notify_runs`): a prune JOB run on a pushed datastore whose enabled
prune jobs are all Sentinel's emergency jobs - one notification per run. The writes are
`pbs_write.create_prune_job`, `set_job_schedule`, `set_own_prune_retention` and `delete_own_job`, nothing else.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time as _time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app import db
from app.config import DEFAULT_TIMEZONE
from app.services import job_view, notifications
from app.services.api_client import APIError
from app.services.conductor import app_defaults, executor, job_retention, observer, pbs_write, proposal_store
from app.services.conductor.engine import CONDUCTOR_LOCK_ID
from app.services.conductor.prefill import KEEP_KEYS
from app.services.conductor.settings import MARK
from app.services.pbs import _pbs_get_payload, fetch_pbs_timezone

logger = logging.getLogger(__name__)

JOB_PREFIX = "bs-emg-"
COMMENT = f"{MARK} emergency prune — do not edit"
KIND = "emergency_prune"  # conductor_takeover.kind of a job Sentinel created
AFTER = timedelta(days=7)  # the job fires this long after the last sign of life
FIRE_AT = time(3, 0)
STALE_AFTER = timedelta(days=2)  # a job not pushed for this long is reported
RETRY_AFTER = timedelta(minutes=15)  # a datastore whose PBS failed is asked again after this long
TZ_KEEP = timedelta(days=1)  # the PBS's timezone is asked once a day
TZ_RETRY = timedelta(hours=1)  # ... and again after this long when it could not be read
NOTIFY_DAYS = 28  # emergency runs looked at (the notification's own dedup keeps 30 days)
READ_TIMEOUT = 10.0
LOCK_WAIT = 30.0  # seconds `ensure` and `remove` wait for the engine's lock
GENERATIONS = 4  # ids per namespace: the next is used when a foreign job holds one
_FUTURE = "host/ (future group)"  # a stand-in for groups the namespace does not have yet (no valid group id)
_DIGEST_CHANGED = "modified configuration"
REASONS = ("no_prune", "no_retention", "unplaced", "unresolved", "unreadable", "mixed_retention")

Place = tuple[str, str, str]  # (pbs_host, store, ns)


# --- pure parts -------------------------------------------------------------------------------


def job_id(store: str, ns: str, generation: int = 0) -> str:
    """The id of the emergency prune job of (store, ns): `bs-emg-` and 24 hex digits of a hash of the pair
    (and the generation, when above 0) - stable, 31 characters, unique per (store, ns), a valid PBS job id."""
    text = f"{store}\0{ns}" + (f"\0{generation}" if generation else "")
    return JOB_PREFIX + hashlib.sha256(text.encode()).hexdigest()[:24]


def job_ids(store: str, ns: str) -> list[str]:
    """Every id the emergency job of (store, ns) may have, first choice first."""
    return [job_id(store, ns, g) for g in range(GENERATIONS)]


def schedule(last_alive: datetime, tz: ZoneInfo) -> str:
    """The calendar event `YYYY-MM-DD 03:00` of the first 03:00 (in `tz`) at or after `last_alive` + 7 days:
    the job never fires earlier than 7 days after the last sign of life. It fires once (see the module)."""
    earliest = (last_alive + AFTER).astimezone(tz)
    day = earliest.date()
    if datetime.combine(day, FIRE_AT, tzinfo=tz) < earliest:
        day += timedelta(days=1)
    return f"{day.isoformat()} {FIRE_AT:%H:%M}"


def fires_at(text: str, tz: ZoneInfo) -> datetime | None:
    """When a schedule of the form `schedule` writes fires (None: another form)."""
    try:
        return datetime.strptime(text.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=tz)
    except ValueError:
        return None


def keep_for(namespace_rows: Iterable[Mapping[str, int]], guests: Iterable[Mapping[str, int]]) -> dict[str, int]:
    """The emergency job's retention of a namespace: for each keep option the MAXIMUM over all sources - the
    namespace's default (for groups it does not have yet) and the retention the observer resolves for each of
    its groups (guests' overrides and rows, offsite copies). A source lacking an option contributes nothing.

    The maximum is NOT a proof that the job keeps what every source keeps: PBS's prune is not monotone (a
    snapshot one option marks REMOVE is skipped by the later ones, so one more option can delete a snapshot a
    source's own rule keeps). `mixed` checks it per source; a namespace where it fails gets no job."""
    most: dict[str, int] = {}
    for keep in (*namespace_rows, *guests):
        for key, value in keep.items():
            if key in KEEP_KEYS:
                most[key] = max(most.get(key, 0), int(value))
    return {key: most[key] for key in KEEP_KEYS if key in most}


# Days of backups the emergency job finds unpruned when it fires: it fires at the first 03:00 at least AFTER
# after the last sign of life, so up to one day more.
GAP_DAYS = AFTER.days + 1


def mixed(keep: Mapping[str, int], sources: Iterable[Mapping[str, int]]) -> bool:
    """Whether the job `keep` could delete a snapshot some group's own retention keeps, for any of `sources`. The
    job fires ONCE, after GAP_DAYS days in which nothing pruned (`job_retention.gap_loses`: identical keep values
    are always safe; anything else is simulated - more options or higher values do not guarantee keeping more)."""
    return any(
        job_retention.gap_loses(source, keep, GAP_DAYS) for source in {_frozen(s): s for s in sources if s}.values()
    )


def _frozen(keep: Mapping[str, int]) -> tuple[tuple[str, int], ...]:
    return tuple(sorted((str(k), int(v)) for k, v in keep.items()))


def fired_since(history: Iterable[Mapping[str, Any]], last_alive: datetime) -> list[dict[str, Any]]:
    """The finished prune JOB runs (kind prune, no group: a `prunejob` names the store only) that started at
    or after `last_alive`, oldest first: {host, store, started, ended, ok, upid}. The caller passes the rows of
    datastores whose enabled prune jobs are all Sentinel's emergency jobs."""
    runs = [
        {k: row.get(k) for k in ("host", "store", "started", "ended", "ok", "upid")}
        for row in history
        if row.get("kind") == "prune"
        and not row.get("group")
        and row.get("ended") is not None
        and row.get("started") is not None
        and row["started"] >= last_alive
    ]
    return sorted(runs, key=lambda r: r["started"])


def _ns_of(job: Mapping[str, Any]) -> str:
    return str(job.get("ns") or "").strip("/")


def _consistent(jid: str, job: Mapping[str, Any], store: str) -> bool:
    """Sentinel's own emergency job: the mark, and the store and namespace its id stands for."""
    return (
        str(job.get("comment") or "").startswith(MARK)
        and str(job.get("store") or "") == store
        and jid in job_ids(store, _ns_of(job))
    )


def is_emergency_job(job: Mapping[str, Any]) -> bool:
    """A prune job of Sentinel's emergency kind: its id starts with `bs-emg-` and its comment with the mark."""
    job_name = str(job.get("id") or job.get("job_id") or "")
    return job_name.startswith(JOB_PREFIX) and str(job.get("comment") or "").startswith(MARK)


def _keep_of(job: Mapping[str, Any]) -> dict[str, int]:
    found = {}
    for key in KEEP_KEYS:
        if key in job and job[key] not in (None, ""):
            try:
                found[key] = int(job[key])
            except (TypeError, ValueError):
                continue
    return found


def _depth_of(job: Mapping[str, Any]) -> int | None:
    value = job.get("max-depth")
    try:
        return None if value in (None, "") else int(value)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class _Job:
    """What Sentinel knows of one of its emergency jobs on the PBS."""

    jid: str
    schedule: str
    keep: tuple[tuple[str, int], ...]
    depth: int | None

    @classmethod
    def of(cls, jid: str, job: Mapping[str, Any]) -> _Job:
        return cls(jid, str(job.get("schedule") or ""), tuple(sorted(_keep_of(job).items())), _depth_of(job))

    @classmethod
    def made(cls, jid: str, sched: str, keep: Mapping[str, int]) -> _Job:
        return cls(jid, sched, tuple(sorted(keep.items())), 0)


def _match(
    place: Place, jobs: Mapping[str, Mapping[str, Any]]
) -> tuple[tuple[str, Mapping[str, Any]] | None, list[str], str | None]:
    """(Sentinel's job of `place` as (id, config) or None, the foreign ids among its ids, the first free id)."""
    _host, store, ns = place
    mine, foreign, free = None, [], None
    for jid in job_ids(store, ns):
        job = jobs.get(jid)
        if job is None:
            free = free or jid
        elif mine is None and _consistent(jid, job, store) and _ns_of(job) == ns:
            mine = (jid, job)
        else:
            foreign.append(jid)
    return mine, foreign, free


@dataclass
class _Memo:
    job: _Job | None  # what Sentinel wrote or read last (None: no job)
    seen: _Job | None  # what the stored configuration said then


# --- what Sentinel wants per namespace ----------------------------------------------------------


@dataclass
class _Inputs:
    """What the retention of the namespaces is resolved from (exactly the observer's inputs)."""

    found: observer._RetentionGuests
    roots: set[Place]
    ns_rows: Mapping[Place, Mapping[str, Any]]
    pbs_rows: Mapping[str, Mapping[str, Any]]
    app: Mapping[str, Any]
    active: set[tuple[str, str]]
    groups: dict[tuple[str, str], dict[str, set[str]]] = field(default_factory=dict)  # ds -> ns -> groups


def _inputs(hosts: Mapping[int, str]) -> _Inputs | None:
    """The retention inputs; None when they cannot be read this round (a passing failure)."""
    try:
        clusters = {c["id"]: c for c in db.list_clusters()}
        settings = {s["cluster_id"]: s for s in db.list_conductor_clusters() if s["cluster_id"] in clusters}
        route_rows = db.list_conductor_routes()
        found = observer._retention_guests(clusters, settings, hosts, route_rows)
        roots = proposal_store.pull_targets(route_rows, db.list_pbs_sync_jobs(), hosts)
        ns_rows = {(n["pbs_host"], n["store"], n["ns"]): n for n in db.list_conductor_namespaces()}
        active = {(d["pbs_host"], d["store"]) for d in db.list_conductor_datastores() if d.get("mode") == "active"}
        inputs = _Inputs(found, roots, ns_rows, db.list_conductor_pbs(), app_defaults.load(), active)
        for row in db.list_snapshot_groups(list(hosts)):
            host = hosts.get(row["pbs_id"])
            if host:
                by_ns = inputs.groups.setdefault((host, row["store"]), {})
                by_ns.setdefault(row["ns"] or "", set()).add(f"{row['backup_type']}/{row['backup_id']}")
        return inputs
    except Exception as exc:
        _warn(("inputs",), f"emergency prune: the retention cannot be read this round ({exc})")
        return None


# (keep, reason, reason parameters): keep {} = no job; None = keep what is there
Wanted = tuple[dict[str, int] | None, str, dict[str, str]]


def _reason(place: Place, missing: list[tuple], inp: _Inputs) -> tuple[str, dict[str, str]]:
    """Why a namespace gets no job (REASONS) and the reason's parameters, for the readiness row."""
    host, store, ns = place
    row = inp.ns_rows.get(place) or {}
    if row.get("no_prune"):
        return "no_prune", {}
    for key in sorted(missing):
        if key in inp.found.unplaced:
            guest, cluster = inp.found.unplaced_by.get(key, (key[3], "?"))
            return "unplaced", {"guest": guest, "cluster": cluster}
    roots_here = [r[2] for r in inp.roots if r[:2] == (host, store)]
    direct = [g.target[2] for g in inp.found.guests if g.target is not None and g.target[:2] == (host, store)]
    follow = job_retention.follows(ns, roots_here, direct)
    source = (host, store, follow) if follow is not None else place
    if (host, store) in inp.active and not job_retention.has_own(inp.ns_rows.get(source)):
        return "no_retention", {}
    return "unresolved", {}


def _assess(host: str, store: str, namespaces: Iterable[str], inp: _Inputs | None) -> dict[str, Wanted]:
    """ns -> (keep, reason) by the observer's own per-group resolution (see the module docstring)."""
    namespaces = sorted(set(namespaces))
    if inp is None or inp.found.blind or (host, store) in inp.found.blocked:
        return {ns: (None, "unreadable", {}) for ns in namespaces}
    keys: dict[str, set[tuple]] = {}
    listed = inp.groups.get((host, store), {})
    for ns in namespaces:
        keys[ns] = {(host, store, ns, g) for g in listed.get(ns, set())} | {(host, store, ns, _FUTURE)}
    for g in inp.found.guests:
        for key in (g.target, g.offsite):
            if key is not None and key[:2] == (host, store) and key[2] in keys:
                keys[key[2]].add(key)
    try:
        resolved = observer._retention(
            set().union(*keys.values()) if keys else set(),
            inp.found.guests,
            inp.roots,
            inp.ns_rows,
            inp.pbs_rows,
            inp.app,
            inp.found.unplaced,
            active=inp.active,
        )
    except Exception as exc:
        _warn(("resolve", host, store), f"emergency prune on {host}/{store}: resolving failed ({exc})")
        return {ns: (None, "unreadable", {}) for ns in namespaces}
    out: dict[str, Wanted] = {}
    for ns, group_keys in keys.items():
        missing = [k for k in group_keys if k not in resolved]
        if missing:
            out[ns] = ({}, *_reason((host, store, ns), missing, inp))
        else:
            sources = [resolved[k] for k in group_keys]
            keep = keep_for([], sources)
            # One job for groups whose rules differ could delete more than a group's own rule: none then.
            out[ns] = ({}, "mixed_retention", {}) if mixed(keep, sources) else (keep, "", {})
    return out


# --- state --------------------------------------------------------------------------------------

_lock = threading.Lock()  # one push / ensure / remove at a time in this process
_mem = threading.Lock()  # the in-memory state below (held only briefly; readers copy under it)
_known: dict[Place, _Memo] = {}
_hold: dict[tuple[str, str], datetime] = {}  # datastore -> not asked again before
_zones: dict[str, tuple[ZoneInfo, datetime]] = {}  # PBS host -> (its timezone, ask again after)
_warned: set[tuple] = set()
_warned_day: date | None = None
_stop_logged = False


def reset() -> None:
    """Forget what was pushed, held, read and logged (tests)."""
    global _warned_day, _stop_logged
    with _mem:
        _known.clear()
        _hold.clear()
        _zones.clear()
        _warned.clear()
        _warned_day = None
        _stop_logged = False


def _now() -> datetime:
    return datetime.now(UTC)


def _warn(key: tuple, message: str, now: datetime | None = None) -> None:
    """Log a problem once per key and day (WARNING)."""
    global _warned_day
    today = (now or _now()).date()
    if _warned_day != today:
        _warned.clear()
        _warned_day = today
    if key in _warned:
        return
    _warned.add(key)
    logger.warning("Conductor: %s", message)


def _digest_changed(exc: BaseException) -> bool:
    return isinstance(exc, APIError) and exc.status == 400 and _DIGEST_CHANGED in str(exc)


def _app_zone() -> ZoneInfo:
    return ZoneInfo(DEFAULT_TIMEZONE)


def _zone(host: str, conn: Mapping[str, Any] | None, now: datetime) -> ZoneInfo:
    """The PBS's timezone, asked once a day (a GET); the app's when it cannot be read."""
    cached = _zones.get(host)
    if cached is not None and cached[1] > now:
        return cached[0]
    if conn is None:
        return cached[0] if cached else _app_zone()
    try:
        name = fetch_pbs_timezone(dict(conn), timeout=READ_TIMEOUT)
        zone = ZoneInfo(name) if name else None
    except Exception as exc:
        _warn(("tz", host), f"emergency prune on {host}: the PBS's timezone could not be read "
              f"({executor.short(exc)}); using {DEFAULT_TIMEZONE}", now)  # fmt: skip
        zone = None
    entry = (_app_zone(), now + TZ_RETRY) if zone is None else (zone, now + TZ_KEEP)
    with _mem:
        _zones[host] = entry
    return entry[0]


def _live_jobs(conn: Mapping[str, Any], store: str) -> dict[str, dict[str, Any]]:
    """The PBS's prune jobs of `store` (id -> configuration), read now."""
    rows = _pbs_get_payload(dict(conn), "/api2/json/config/prune", retries=0, timeout=READ_TIMEOUT).get("data")
    if not isinstance(rows, list):
        raise APIError("PBS answered /config/prune with something that is no list")
    return {str(r["id"]): dict(r) for r in rows if isinstance(r, dict) and r.get("id") and r.get("store") == store}


def _stored_jobs(hosts: Mapping[int, str]) -> dict[tuple[str, str], dict[str, dict[str, Any]]]:
    """(host, store) -> id -> the stored configuration of each emergency-id job (hourly job-config sync)."""
    found: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    for row in db.list_pbs_jobs("prune"):
        host = hosts.get(row["owner_id"])
        if host and str(row["job_id"]).startswith(JOB_PREFIX):
            job = {"id": row["job_id"], "store": row["store"], "comment": row["comment"], **dict(row.get("raw") or {})}
            found.setdefault((host, str(row["store"])), {})[str(row["job_id"])] = job
    return found


def _namespaces(
    host: str, store: str, inp: _Inputs | None, stored: Mapping[str, Mapping[str, Any]], remembered: list[dict]
) -> set[str]:
    """The namespaces of the datastore that get a job: those with groups, those guests write into, and those
    that have an emergency job already."""
    found = {str((r.get("original") or {}).get("ns") or "") for r in remembered}
    found |= {_ns_of(job) for jid, job in stored.items() if _consistent(jid, job, store)}
    with _mem:
        found |= {place[2] for place in _known if place[:2] == (host, store)}
    if inp is not None:
        found |= set(inp.groups.get((host, store), {}))
        for g in inp.found.guests:
            found |= {k[2] for k in (g.target, g.offsite) if k is not None and k[:2] == (host, store)}
    return found


def _set_known(place: Place, memo: _Memo) -> None:
    with _mem:
        _known[place] = memo


def _known_state(
    place: Place, stored: Mapping[str, Mapping[str, Any]], known: Mapping[Place, _Memo] | None = None
) -> tuple[_Job | None, _Job | None]:
    """(what is known of the job, what the stored configuration says). The memory of the last own write wins
    unless the stored row changed since it (then the stored row is newer and replaces the memory - only when
    reading the live memory, not a copy `known`)."""
    mine, _foreign, _free = _match(place, stored)
    from_store = _Job.of(*mine) if mine else None
    with _mem:
        memo = (_known if known is None else known).get(place)
    if memo is None:
        return from_store, from_store
    if from_store != memo.seen and from_store != memo.job:
        if known is None:
            _set_known(place, _Memo(from_store, from_store))
        return from_store, from_store
    return memo.job, from_store


def _needs_write(want: dict[str, int] | None, known: _Job | None, sched: str, create: bool) -> bool:
    if want == {}:
        return known is not None
    if want is None:
        return known is not None and known.schedule != sched
    if known is None:
        return create
    return known.schedule != sched or dict(known.keep) != want or known.depth != 0


def _close_rows(host: str, store: str, ids: Iterable[str], now: datetime) -> None:
    ids = set(ids)
    for row in db.list_takeover(host, store):
        if row["kind"] == KIND and row["job_id"] in ids:
            db.mark_restored(row["id"], now)


def _apply(
    conn: Mapping[str, Any],
    place: Place,
    want: dict[str, int] | None,
    live: Mapping[str, Mapping[str, Any]],
    sched: str,
    seen: _Job | None,
    now: datetime,
    create: bool,
) -> bool:
    """Bring one emergency job to what is wanted, from the live configuration. Raises APIError/ValueError.
    False: a wanted job could not be made (no free job id)."""
    host, store, ns = place
    mine, foreign, free = _match(place, live)
    for jid in foreign:
        _warn(("foreign", host, store, jid), f"prune job {jid} on {host}/{store} is not Sentinel's emergency job "
              f"of namespace {ns or '/'} (edited or not marked); left alone", now)  # fmt: skip
    if want == {}:
        if mine is not None:
            pbs_write.delete_own_job(conn, "prune", mine[0])
        _close_rows(host, store, [mine[0]] if mine else job_ids(store, ns), now)
        _set_known(place, _Memo(None, seen))
        return True
    if mine is None:
        if want is None or not create:
            _close_rows(host, store, job_ids(store, ns), now)  # gone (deleted by hand): no phantom row
            _set_known(place, _Memo(None, seen))
            return True
        if free is None:
            _warn(("no_id", *place), f"emergency prune on {host}/{store}: no free job id for {ns or '/'}", now)
            return False
        if not any(r["kind"] == KIND and r["job_id"] == free for r in db.list_takeover(host, store)):
            db.remember_takeover(host, store, KIND, free, {"ns": ns}, now)  # before the write, like the takeover
        pbs_write.create_prune_job(conn, free, store, ns, sched, want, COMMENT, max_depth=0)
        _set_known(place, _Memo(_Job.made(free, sched, want), seen))
        return True
    jid, job = mine
    current = _Job.of(jid, job)
    if current.schedule != sched:
        pbs_write.set_job_schedule(conn, "prune", jid, sched)
        current = _Job(jid, sched, current.keep, current.depth)
        _set_known(place, _Memo(current, seen))
    if want is not None and (dict(current.keep) != want or current.depth != 0):
        pbs_write.set_own_prune_retention(conn, jid, want, max_depth=0)
        current = _Job.made(jid, sched, want)
    _set_known(place, _Memo(current, seen))
    return True


def _datastore(
    host: str,
    store: str,
    now: datetime,
    inp: _Inputs | None,
    stored: Mapping[tuple[str, str], Mapping[str, Mapping[str, Any]]],
    *,
    create: bool = True,
    held: bool = True,
) -> bool:
    """Push (or create, change, delete) the emergency jobs of one datastore. `create`: new jobs may be made
    (an active datastore; not one that is only still being handed back). True: everything due was done (or
    nothing was due); False: something is left to the next push (held, no connection, a read or write failed,
    no free job id)."""
    conn = executor.connection_for(host)
    sched = schedule(now, _zone(host, conn, now))
    here = stored.get((host, store), {})
    remembered = [r for r in db.list_takeover(host, store) if r["kind"] == KIND]
    names = _namespaces(host, store, inp, here, remembered)
    wanted = _assess(host, store, names, inp)
    todo: list[tuple[Place, dict[str, int] | None, _Job | None]] = []
    for ns in sorted(names):
        place = (host, store, ns)
        want = wanted[ns][0]
        known, seen = _known_state(place, here)
        if _needs_write(want, known, sched, create):
            todo.append((place, want, seen))
    if not todo:
        return True
    if held and _hold.get((host, store), now) > now:
        return False
    if conn is None:
        _warn(("conn", host, store), f"emergency prune on {host}/{store}: no PBS connection with a token", now)
        return False
    try:
        live = _live_jobs(conn, store)
    except Exception as exc:
        with _mem:
            _hold[(host, store)] = now + RETRY_AFTER
        _warn(("read", host, store), f"emergency prune on {host}/{store}: reading the prune jobs failed: "
              f"{executor.short(exc)}", now)  # fmt: skip
        return False
    done = True
    for place, want, seen in todo:
        if _stopped(now):  # re-read before each write: a stop set during this push holds the rest
            _warn(("stopped_midway", host, store), f"emergency prune on {host}/{store}: global stop set during "
                  "the push; the remaining jobs are not written", now)  # fmt: skip
            return False
        try:
            done = _apply(conn, place, want, live, sched, seen, now, create) and done
        except (APIError, ValueError) as exc:
            done = False
            # What is known stays (the next tick still sees the write as due and reads the PBS again first).
            if not _digest_changed(exc):
                with _mem:
                    _hold[(host, store)] = now + RETRY_AFTER
            _warn(("write", *place), f"emergency prune job of {place[2] or '/'} on {host}/{store}: "
                  f"{executor.short(exc)}", now)  # fmt: skip
            if not _digest_changed(exc) and isinstance(exc, APIError) and exc.status is None:
                return False  # the PBS does not answer: the other jobs of it wait as well
    return done


def _hosts() -> dict[int, str]:
    return {c["id"]: job_view.pbs_host(c["api_url"]) for c in db.list_pbs_connections()}


def _pushed() -> list[tuple[str, str, bool, datetime | None, bool]]:
    """(host, store, active, watched since, duties open) of every datastore whose emergency jobs are looked
    after: the active ones and those with open emergency rows. `duties open`: a prune/verify/GC takeover row is
    still open (a hand-back or a dismissal is still to come); without one a non-active datastore's emergency
    jobs are to be removed."""
    found: dict[tuple[str, str], tuple[bool, datetime | None]] = {}
    for d in db.list_conductor_datastores():
        if d.get("mode") == "active":
            found[(d["pbs_host"], d["store"])] = (True, d.get("active_since"))
    duties: set[tuple[str, str]] = set()
    for row in db.list_open_takeovers():
        key = (row["pbs_host"], row["store"])
        if row["kind"] != KIND:
            duties.add(key)
        elif key not in found:
            found[key] = (False, row["taken_at"])
        elif not found[key][0]:
            found[key] = (False, min(found[key][1] or row["taken_at"], row["taken_at"]))
    return [(h, s, active, since, (h, s) in duties) for (h, s), (active, since) in sorted(found.items())]


def _stopped(now: datetime) -> bool:
    return observer._switches(now)[1]


# --- the entry points ---------------------------------------------------------------------------


def push(now: datetime) -> None:
    """Keep the emergency jobs 7 days ahead (see the module docstring). Never raises for a PBS or a datastore;
    one push at a time, under the engine's advisory lock (a tick busy elsewhere: skipped this time). A
    datastore that is no longer active and has nothing else open gets its emergency jobs REMOVED (each tick
    until that works, with the per-datastore back-off); while the removal fails they are not pushed (the failed
    removal holds the datastore, `_retry_removal`), so they fire at most 7 days after their last push."""
    global _stop_logged
    with _lock:
        targets = _pushed()
        if not targets:
            return
        with db.advisory_lock(CONDUCTOR_LOCK_ID) as lock:
            if not lock.acquired:
                return
            hosts = _hosts()
            try:
                notify_runs([t[:4] for t in targets], hosts, now)
            except Exception:
                logger.exception("Conductor: looking for emergency prune runs failed")
            stop = _stopped(now)
            if stop and not _stop_logged:
                logger.info("Conductor: global stop - the emergency prune jobs are no longer pushed")
            _stop_logged = stop
            inp = None if stop else _inputs(hosts)
            stored = {} if stop else _stored_jobs(hosts)
            for host, store, active, _since, duties in targets:
                try:
                    # A removal left over from a hand-back is retried also under the stop (it only removes
                    # what Sentinel made); only the PUSH is skipped then.
                    if not active and not duties and _retry_removal(host, store, now):
                        continue
                    if stop:
                        continue
                    _datastore(host, store, now, inp, stored, create=active)
                except Exception as exc:
                    _warn(("datastore", host, store), f"emergency prune on {host}/{store} failed: {exc}", now)
            if stop:
                return
            try:
                _notify_stale([(h, s) for h, s, *_rest in targets], now)
            except Exception:
                logger.exception("Conductor: looking for stale emergency prune jobs failed")


def _retry_removal(host: str, store: str, now: datetime) -> bool:
    """The removal a hand-back could not finish, tried again by the push (it holds the lock). True: removed,
    nothing left; False: held or failed. A failure sets the hold, and `_datastore` (held=True) then skips the
    push of the same datastore: the jobs are NOT pushed while the removal keeps failing (they fire at most 7 days
    after their last push - kept that way on purpose)."""
    if _hold.get((host, store), now) > now:
        return False
    if _remove(host, store, now):
        return True
    with _mem:
        _hold[(host, store)] = now + RETRY_AFTER
    _warn(("retry_remove", host, store), f"emergency prune jobs of {host}/{store} could not be removed yet; "
          "tried again automatically", now)  # fmt: skip
    return False


def _locked(what: str, pbs_host: str, store: str, work: Any) -> bool:
    """Run `work()` under this process's lock and the engine's advisory lock, waiting at most `LOCK_WAIT` in
    total (a click must not sit behind a long push). False when the wait ran out."""
    deadline = _time.monotonic() + LOCK_WAIT
    if not _lock.acquire(timeout=LOCK_WAIT):
        logger.warning("Conductor: %s of %s/%s not done: another emergency push is running", what, pbs_host, store)
        return False
    try:
        with db.advisory_lock(CONDUCTOR_LOCK_ID, wait=max(0.0, deadline - _time.monotonic())) as lock:
            if not lock.acquired:
                logger.warning("Conductor: %s of %s/%s not done: the tick lock is busy", what, pbs_host, store)
                return False
            return bool(work())
    finally:
        _lock.release()


def ensure(pbs_host: str, store: str, now: datetime) -> bool:
    """Create Sentinel's emergency prune jobs of the datastore (the takeover, right after the switch to
    active). Waits at most `LOCK_WAIT`. Never raises; False = not done now, e.g. a wanted job could not be
    created (the next push tries again; readiness shows the namespace as missing its job)."""

    def work() -> bool:
        hosts = _hosts()
        return _datastore(pbs_host, store, now, _inputs(hosts), _stored_jobs(hosts), held=False)

    try:
        return _locked("creating the emergency prune jobs", pbs_host, store, work)
    except Exception:
        logger.exception("Conductor: creating the emergency prune jobs of %s/%s failed", pbs_host, store)
        return False


def remove(pbs_host: str, store: str) -> bool:
    """Delete Sentinel's emergency prune jobs of the datastore (the hand-back): every remembered job and every
    job on the PBS that is Sentinel's by id, mark, store and namespace. Anything else is never deleted. Waits at
    most `LOCK_WAIT` for the locks so a push cannot recreate a job just removed. Never raises; True = nothing
    of Sentinel's is left. Otherwise the push tries again by itself."""
    now = _now()
    try:
        return _locked("removing the emergency prune jobs", pbs_host, store, lambda: _remove(pbs_host, store, now))
    except Exception:
        logger.exception("Conductor: removing the emergency prune jobs of %s/%s failed", pbs_host, store)
        return False


def _remove(pbs_host: str, store: str, now: datetime) -> bool:
    with _mem:
        for place in [p for p in _known if p[:2] == (pbs_host, store)]:
            del _known[place]
    rows = [r for r in db.list_takeover(pbs_host, store) if r["kind"] == KIND]
    conn = executor.connection_for(pbs_host)
    if conn is None:
        if rows:
            _warn(("remove_conn", pbs_host, store), f"emergency prune jobs of {pbs_host}/{store} not removed: "
                  "no connection", now)  # fmt: skip
        return not rows
    try:
        live = _live_jobs(conn, store)
    except Exception as exc:
        _warn(("remove_read", pbs_host, store), f"reading the prune jobs of {pbs_host}/{store} failed: "
              f"{executor.short(exc)}", now)  # fmt: skip
        return False
    ids = {str(r["job_id"]) for r in rows} | {jid for jid, job in live.items() if _consistent(jid, job, store)}
    complete = True
    for jid in sorted(ids):
        job = live.get(jid)
        if job is None or not _consistent(jid, job, store):
            if job is not None:
                _warn(("foreign", pbs_host, store, jid), f"prune job {jid} on {pbs_host}/{store} is not Sentinel's "
                      "emergency job (edited or not marked); left alone", now)  # fmt: skip
            _close_rows(pbs_host, store, [jid], now)
            continue
        try:
            pbs_write.delete_own_job(conn, "prune", jid)
        except (APIError, ValueError) as exc:
            _warn(("remove", pbs_host, store, jid), f"emergency prune job {jid} on {pbs_host}/{store} not deleted: "
                  f"{executor.short(exc)}", now)  # fmt: skip
            complete = False
            continue
        _close_rows(pbs_host, store, [jid], now)
    return complete


_UNSET: Any = object()


def inputs() -> _Inputs | None:
    """The retention inputs, read once (None: unreadable this round) - for a page that asks `uncovered_rows`
    and `missing` of several datastores."""
    return _inputs(_hosts())


def uncovered_rows(pbs_host: str, store: str, inp: _Inputs | None = _UNSET) -> list[tuple[str, str, dict[str, str]]]:
    """(ns, reason, reason parameters) of each namespace of the datastore WITHOUT an emergency job (REASONS):
    if Sentinel dies, nothing prunes there. "unreadable": the inputs cannot be read this round (an existing job
    stays, nothing is created). "unplaced" names the guest and its cluster. Fresh from the database (`inp`:
    inputs read already by `inputs()`)."""
    hosts = _hosts()
    if inp is _UNSET:
        inp = _inputs(hosts)
    stored = _stored_jobs(hosts).get((pbs_host, store), {})
    remembered = [r for r in db.list_takeover(pbs_host, store) if r["kind"] == KIND]
    names = _namespaces(pbs_host, store, inp, stored, remembered)
    out = []
    for ns, (want, reason, params) in sorted(_assess(pbs_host, store, names, inp).items()):
        if not want:  # {}: no job; None: cannot be told this round
            out.append((ns, reason, params))
    return out


def missing(pbs_host: str, store: str, inp: _Inputs | None = _UNSET) -> list[str]:
    """The namespaces of the datastore whose emergency job is WANTED (a retention is certain) but absent: not
    in the stored job configurations of the hourly sync, nor in the memory of Sentinel's own last write (that
    wins until the stored row changes). Distinct from `uncovered` (no job wanted). No PBS call (`inp`: inputs
    read already by `inputs()`)."""
    hosts = _hosts()
    if inp is _UNSET:
        inp = _inputs(hosts)
    if inp is None:
        return []
    stored = _stored_jobs(hosts).get((pbs_host, store), {})
    remembered = [r for r in db.list_takeover(pbs_host, store) if r["kind"] == KIND]
    names = _namespaces(pbs_host, store, inp, stored, remembered)
    with _mem:
        known = dict(_known)
    out = []
    for ns, (want, _why, _params) in sorted(_assess(pbs_host, store, names, inp).items()):
        if want and _known_state((pbs_host, store, ns), stored, known)[0] is None:
            out.append(ns)
    return out


def uncovered(pbs_host: str, store: str) -> list[tuple[str, str]]:
    """(ns, reason) of `uncovered_rows`."""
    return [(ns, reason) for ns, reason, _params in uncovered_rows(pbs_host, store)]


def stale(pbs_host: str, store: str, now: datetime) -> list[tuple[str, str]]:
    """(ns, schedule) of each emergency job of the datastore whose last push lies more than `STALE_AFTER` back:
    its schedule fires less than 7 days - 2 days ahead (or is of another form). From what is known (no PBS
    call; the memory is copied under its lock); the PBS's timezone as last read."""
    hosts = _hosts()
    stored = _stored_jobs(hosts).get((pbs_host, store), {})
    with _mem:
        known = dict(_known)
        zone = _zones.get(pbs_host, (_app_zone(), now))[0]
    places = {p for p in known if p[:2] == (pbs_host, store)}
    places |= {(pbs_host, store, _ns_of(j)) for jid, j in stored.items() if _consistent(jid, j, store)}
    out = []
    for place in sorted(places):
        job, _seen = _known_state(place, stored, known)
        if job is None:
            continue
        fire = fires_at(job.schedule, zone)
        if fire is None or fire < now + AFTER - STALE_AFTER:
            out.append((place[2], job.schedule))
    return out


def watched(ds_keys: Iterable[tuple[str, str]], modes: Mapping[tuple[str, str], str]) -> list[tuple[str, str]]:
    """Of `ds_keys`: the active datastores and those still holding open emergency rows (stale checks)."""
    open_rows = {(r["pbs_host"], r["store"]) for r in db.list_open_takeovers() if r["kind"] == KIND}
    return sorted(k for k in ds_keys if modes.get(k) == "active" or k in open_rows)


def stopped(now: datetime) -> bool:
    """The global stop: the emergency jobs are not pushed (they take over after their time)."""
    return _stopped(now)


def _notify_stale(targets: list[tuple[str, str]], now: datetime) -> None:
    for host, store in targets:
        for ns, sched in stale(host, store, now):
            subject = f"{host}/{store}" + (f"/{ns}" if ns else "")
            try:
                notifications.notify_conductor("emergency_stale", subject, sched)
            except Exception:
                logger.exception("Conductor: notification emergency_stale for %s failed", subject)


def notify_runs(targets: list[tuple[str, str, bool, datetime | None]], hosts: Mapping[int, str], now: datetime) -> None:
    """One notification per prune-job run (`fired_since`) on a pushed datastore whose enabled prune jobs
    (stored configuration) are all Sentinel's emergency jobs, looked for since the datastore became active (or
    its oldest open emergency row; at most `NOTIFY_DAYS` back; deduplicated per run in the database)."""
    enabled: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for row in db.list_pbs_jobs("prune"):
        host = hosts.get(row["owner_id"])
        if host and row["enabled"] and str(row["schedule"] or "").strip():
            enabled.setdefault((host, row["store"]), []).append({"id": row["job_id"], "comment": row["comment"]})
    watched = {}
    for host, store, _active, since in targets:
        jobs = enabled.get((host, store), [])
        if jobs and all(is_emergency_job(j) for j in jobs):
            watched[(host, store)] = max(since or now, now - timedelta(days=NOTIFY_DAYS))
    if not watched:
        return
    ids = [pid for pid, host in hosts.items() if host in {k[0] for k in watched}]
    seen: set[tuple[str, str]] = set()
    history = []
    for row in db.list_prune_job_runs(ids, min(watched.values())):
        host = hosts.get(row["pbs_id"])
        if host and (host, row["upid"]) not in seen:
            seen.add((host, row["upid"]))
            history.append({**row, "host": host})
    for key, since in sorted(watched.items()):
        rows = [r for r in history if (r["host"], r["store"]) == key]
        for run in fired_since(rows, since):
            started, ended = run["started"].astimezone(UTC), run["ended"].astimezone(UTC)
            detail = f"{started:%Y-%m-%d %H:%M} – {ended:%Y-%m-%d %H:%M} UTC"
            try:
                notifications.notify_conductor("emergency_ran", f"{key[0]}/{key[1]}", detail)
            except Exception:
                logger.exception("Conductor: notification emergency_ran for %s/%s failed", *key)
