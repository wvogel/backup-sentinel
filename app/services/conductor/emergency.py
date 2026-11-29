"""Sentinel's emergency prune jobs: a dead-man's switch on every datastore it conducts (`active`).

For each namespace of such a datastore Sentinel creates and owns ONE PBS prune job (`job_id(store, ns)`,
comment `COMMENT`, `max-depth` 0: that namespace only, never a child). Its schedule is a calendar DATE,
`YYYY-MM-DD 03:00`, the first 03:00 at least 7 days after Sentinel's last sign of life (`schedule`); while
Sentinel is alive `push` moves it forward once a day, so it never fires. When Sentinel is gone, it fires
after 7 days so the datastore does not fill up.

Accepted limitations:
- the job fires ONCE, 7 days after the last sign of life, not daily (A5: no single calendar expression
  says "from a date, then daily", and a later push needs Sentinel);
- a PBS calendar event has no timezone (it is the PBS's local time): the date is computed in the app's
  timezone (`DEFAULT_TIMEZONE`), assuming PBS and Sentinel share it. Off by a few hours at most, and the
  margin is 7 days.

What the job keeps (`keep_for`): never harder than Sentinel itself, never in a namespace set to "do not
prune". Where the retention of a namespace cannot be told with certainty (the observer's fail-closed
cases), no job is created that round, and an existing one keeps its keep values but its schedule is still
pushed (it never deletes more, and it never fires early).

`push(now)` runs at the start of every conductor tick (`app.web.sync.conductor_tick`, before the engine,
in its own try). It decides from what is known without asking the PBS - the in-memory record of its own
writes and the stored job configurations of the hourly sync - and reads the PBS's prune jobs only for a
datastore where something is to be written. At most one schedule write per job per day; a keep change
is written when it differs. Under the GLOBAL STOP switch nothing is pushed (the emergency jobs take over);
under pause and PBS maintenance pushing goes on. Errors are logged once per job per day (WARNING); a
datastore whose PBS failed is retried after `RETRY_AFTER`. A PBS refusing because its configuration
digest changed is not retried in the same tick (the next one reads again).

The takeover calls `ensure` once the datastore's own prune jobs are disabled; the hand-back calls `remove`.
Which jobs Sentinel created is remembered in `conductor_takeover` (kind `emergency_prune`).

Return from an emergency (`fired_since`, `notify_runs`): a prune JOB run on an active datastore whose
enabled prune jobs are all Sentinel's emergency jobs means Sentinel was away - one notification per run.
The writes are `pbs_write.create_prune_job`, `set_job_schedule`, `set_own_prune_retention` and
`delete_own_job`, nothing else.
"""

from __future__ import annotations

import hashlib
import logging
import threading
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
from app.services.conductor import settings as chain
from app.services.conductor.prefill import KEEP_KEYS
from app.services.conductor.settings import MARK
from app.services.pbs import _pbs_get_payload

logger = logging.getLogger(__name__)

JOB_PREFIX = "bs-emg-"
COMMENT = f"{MARK} emergency prune — do not edit"
KIND = "emergency_prune"  # conductor_takeover.kind of a job Sentinel created
AFTER = timedelta(days=7)  # the job fires this long after the last sign of life
FIRE_AT = time(3, 0)
RETRY_AFTER = timedelta(minutes=15)  # a datastore whose PBS failed is asked again after this long
NOTIFY_DAYS = 28  # emergency runs looked at (the notification's own dedup keeps 30 days)
READ_TIMEOUT = 10.0
LOCK_ID = 0x4253454D  # pg advisory lock "BSEM": one push at a time across processes
_DIGEST_CHANGED = "modified configuration"

Place = tuple[str, str, str]  # (pbs_host, store, ns)


# --- pure parts -------------------------------------------------------------------------------


def job_id(store: str, ns: str) -> str:
    """The id of the emergency prune job of (store, ns): `bs-emg-` and 24 hex digits of a hash of the pair -
    stable, 31 characters, unique per (store, ns), a valid PBS job id."""
    return JOB_PREFIX + hashlib.sha256(f"{store}\0{ns}".encode()).hexdigest()[:24]


def schedule(last_alive: datetime, tz: ZoneInfo) -> str:
    """The calendar event `YYYY-MM-DD 03:00` of the first 03:00 (in `tz`) at or after `last_alive` + 7 days:
    the job never fires earlier than 7 days after the last sign of life. It fires once (see the module)."""
    earliest = (last_alive + AFTER).astimezone(tz)
    day = earliest.date()
    if datetime.combine(day, FIRE_AT, tzinfo=tz) < earliest:
        day += timedelta(days=1)
    return f"{day.isoformat()} {FIRE_AT:%H:%M}"


def keep_for(namespace_rows: Iterable[Mapping[str, int]], guests: Iterable[Mapping[str, int]]) -> dict[str, int]:
    """The emergency job's retention of a namespace: for each keep option the MAXIMUM over all sources - the
    namespace's resolved rows (daily, weekly, offsite as applicable) and the resolved retention of every guest
    writing into it (its override, else its cadence's row). A source lacking an option contributes nothing
    to it.

    Why the maximum: PBS keeps the UNION of what each option selects, so raising an option or adding one
    only keeps more. The maximum per option therefore keeps a superset of what every single source keeps:
    for every source and every option it uses, the job's value is >= the source's. The job never prunes
    harder than Sentinel would for any group of the namespace."""
    most: dict[str, int] = {}
    for keep in (*namespace_rows, *guests):
        for key, value in keep.items():
            if key in KEEP_KEYS:
                most[key] = max(most.get(key, 0), int(value))
    return {key: most[key] for key in KEEP_KEYS if key in most}


def fired_since(history: Iterable[Mapping[str, Any]], last_alive: datetime) -> list[dict[str, Any]]:
    """The finished prune JOB runs (kind prune, no group: a `prunejob` names the store only) that started at
    or after `last_alive`, oldest first: {host, store, started, ended, ok, upid}. The caller passes the rows of
    datastores whose enabled prune jobs are all Sentinel's emergency jobs; while Sentinel is alive such a job
    never fires, so each run is emergency operation."""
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


def is_emergency_job(job: Mapping[str, Any]) -> bool:
    """A prune job of Sentinel's emergency kind: its id starts with `bs-emg-` and its comment with the mark."""
    job_name = str(job.get("id") or job.get("job_id") or "")
    return job_name.startswith(JOB_PREFIX) and str(job.get("comment") or "").startswith(MARK)


def _ours(job: Mapping[str, Any]) -> bool:
    return str(job.get("comment") or "").startswith(MARK)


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

    schedule: str
    keep: Mapping[str, int]
    depth: int | None
    foreign: bool = False  # the id is ours but the comment no longer carries the mark: never touched

    @classmethod
    def of(cls, job: Mapping[str, Any]) -> _Job:
        return cls(str(job.get("schedule") or ""), _keep_of(job), _depth_of(job), not _ours(job))


_GONE = None  # known: no such job


# --- what Sentinel wants per namespace ----------------------------------------------------------


@dataclass
class _Inputs:
    """What the retention of the namespaces is resolved from (as the observer resolves it)."""

    found: observer._RetentionGuests
    roots: set[Place]
    ns_rows: Mapping[Place, Mapping[str, Any]]
    pbs_rows: Mapping[str, Mapping[str, Any]]
    app: Mapping[str, Any]
    groups: dict[tuple[str, str], dict[str, set[str]]] = field(default_factory=dict)  # ds -> ns -> groups


def _inputs(hosts: Mapping[int, str]) -> _Inputs | None:
    """The retention inputs; None when they cannot be read (then nothing is created and existing jobs only
    get their schedule pushed)."""
    try:
        clusters = {c["id"]: c for c in db.list_clusters()}
        settings = {s["cluster_id"]: s for s in db.list_conductor_clusters() if s["cluster_id"] in clusters}
        route_rows = db.list_conductor_routes()
        found = observer._retention_guests(clusters, settings, hosts, route_rows)
        roots = proposal_store.pull_targets(route_rows, db.list_pbs_sync_jobs(), hosts)
        ns_rows = {(n["pbs_host"], n["store"], n["ns"]): n for n in db.list_conductor_namespaces()}
        inputs = _Inputs(found, roots, ns_rows, db.list_conductor_pbs(), app_defaults.load())
        for row in db.list_snapshot_groups(list(hosts)):
            host = hosts.get(row["pbs_id"])
            if host:
                by_ns = inputs.groups.setdefault((host, row["store"]), {})
                by_ns.setdefault(row["ns"] or "", set()).add(f"{row['backup_type']}/{row['backup_id']}")
        return inputs
    except Exception as exc:
        _warn(("inputs",), f"emergency prune: the retention cannot be resolved ({exc}); no job is created")
        return None


def _wanted(place: Place, inp: _Inputs | None) -> dict[str, int] | None:
    """The keep of the emergency job of `place`: a retention; `{}` = no job (do not prune, or a source
    resolves to "do not prune"); None = not certain this round (no new job, an existing one keeps its keep)."""
    if inp is None:
        return None
    host, store, ns = place
    found = inp.found
    if found.blind or (host, store) in found.blocked:
        return None
    row = inp.ns_rows.get(place)
    if row and row.get("no_prune"):
        return {}
    here = inp.groups.get((host, store), {}).get(ns, set())
    if any(ds == (host, store) and group in here for ds, group in found.unplaced):
        return None

    def resolve(at: Place, override: Any, cadence: str | None, pull: bool) -> Any:
        return chain.resolve_retention(
            override, cadence, inp.ns_rows.get(at), inp.pbs_rows.get(at[0]), inp.app, pull_target=pull
        )

    # As the observer (task 9): a namespace below a pull root that no guest backs up into follows the root's
    # offsite retention for every group; on an active datastore (all the emergency jobs are on one) a
    # namespace - or for a follower its root - without a retention row of its own is not pruned: no job.
    roots_here = [r[2] for r in inp.roots if r[:2] == place[:2]]
    direct = [g.target[2] for g in found.guests if g.target is not None and g.target[:2] == place[:2]]
    follow = job_retention.follows(ns, roots_here, direct)
    source = (host, store, follow) if follow is not None else place
    if not job_retention.has_own(inp.ns_rows.get(source)):
        return {}
    pull = place in inp.roots
    if follow is not None:
        rows = [resolve(source, None, None, True)]  # every group here follows the root's offsite retention
    else:
        rows = [resolve(place, None, "daily", pull)]  # any group of no known guest: the namespace's default
    guests = []
    for g in found.guests:
        if g.target is not None and g.target[:3] == place:
            guests.append(resolve(place, g.override, g.cadence, pull))
        if g.offsite is not None and g.offsite[:3] == place:
            above = [r for r in inp.roots if r[:2] == place[:2] and observer._under(ns, r[2])]
            if not above:
                return None  # the observer gives such a copy no retention: Sentinel would not prune it
            root = max(above, key=lambda r: len(r[2]))
            if not job_retention.has_own(inp.ns_rows.get(root)):
                return {}
            rows.append(resolve(root, None, None, True))
    sources = [*rows, *guests]
    if any(isinstance(s, Mapping) and not s for s in sources):
        return {}
    if any(observer._valid_keep(s) is None for s in sources):
        return None
    return keep_for(rows, guests)


# --- state --------------------------------------------------------------------------------------

_lock = threading.Lock()
_known: dict[Place, _Job | None] = {}  # what Sentinel itself wrote or read last (None: no job)
_hold: dict[tuple[str, str], datetime] = {}  # datastore -> not asked again before
_warned: set[tuple] = set()
_warned_day: date | None = None
_stop_logged = False


def reset() -> None:
    """Forget what was pushed, held and logged (tests)."""
    global _warned_day, _stop_logged
    with _lock:
        _known.clear()
        _hold.clear()
        _warned.clear()
        _warned_day = None
        _stop_logged = False


def _warn(key: tuple, message: str, now: datetime | None = None) -> None:
    """Log a problem once per key and day (WARNING)."""
    global _warned_day
    today = (now or datetime.now(UTC)).date()
    if _warned_day != today:
        _warned.clear()
        _warned_day = today
    if key in _warned:
        return
    _warned.add(key)
    logger.warning("Conductor: %s", message)


def _digest_changed(exc: BaseException) -> bool:
    return isinstance(exc, APIError) and exc.status == 400 and _DIGEST_CHANGED in str(exc)


def _live_jobs(conn: Mapping[str, Any], store: str) -> dict[str, dict[str, Any]]:
    """The PBS's prune jobs of `store` (id -> configuration), read now."""
    rows = _pbs_get_payload(dict(conn), "/api2/json/config/prune", retries=0, timeout=READ_TIMEOUT).get("data")
    if not isinstance(rows, list):
        raise APIError("PBS answered /config/prune with something that is no list")
    return {str(r["id"]): dict(r) for r in rows if isinstance(r, dict) and r.get("id") and r.get("store") == store}


def _stored_jobs(hosts: Mapping[int, str]) -> dict[tuple[str, str], dict[str, Any]]:
    """(host, job id) -> the stored configuration of each emergency job (hourly job-config sync)."""
    found = {}
    for row in db.list_pbs_jobs("prune"):
        host = hosts.get(row["owner_id"])
        if host and str(row["job_id"]).startswith(JOB_PREFIX):
            found[(host, str(row["job_id"]))] = {"id": row["job_id"], **dict(row.get("raw") or {})}
    return found


def _namespaces(host: str, store: str, inp: _Inputs | None, stored: Mapping, remembered: list[dict]) -> set[str]:
    """The namespaces of the datastore that get a job: those with groups, those guests write into, and those
    that have an emergency job already."""
    found = {str((r.get("original") or {}).get("ns") or "") for r in remembered}
    found |= {str(job.get("ns") or "") for (h, _id), job in stored.items() if h == host and job.get("store") == store}
    found |= {place[2] for place in _known if place[:2] == (host, store)}
    if inp is not None:
        found |= set(inp.groups.get((host, store), {}))
        for g in inp.found.guests:
            found |= {k[2] for k in (g.target, g.offsite) if k is not None and k[:2] == (host, store)}
    return found


def _needs_write(want: dict[str, int] | None, known: _Job | None, wanted_schedule: str) -> bool:
    if known is not None and known.foreign:
        return False
    if want == {}:
        return known is not None
    if want is None:
        return known is not None and known.schedule != wanted_schedule
    return known is None or known.schedule != wanted_schedule or dict(known.keep) != want or known.depth != 0


def _close_rows(host: str, store: str, jid: str, now: datetime) -> None:
    for row in db.list_takeover(host, store):
        if row["kind"] == KIND and row["job_id"] == jid:
            db.mark_restored(row["id"], now)


def _apply(
    conn: Mapping[str, Any],
    place: Place,
    want: dict[str, int] | None,
    job: Mapping[str, Any] | None,
    wanted_schedule: str,
    now: datetime,
) -> None:
    """Bring one emergency job to what is wanted, from its live configuration. Raises APIError/ValueError."""
    host, store, ns = place
    jid = job_id(store, ns)
    if job is not None and not _ours(job):
        _known[place] = _Job.of(job)
        _warn(("foreign", *place), f"prune job {jid} on {host}/{store} no longer carries the mark; left alone", now)
        return
    if want == {}:
        if job is not None:
            pbs_write.delete_own_job(conn, "prune", jid)
        _close_rows(host, store, jid, now)
        _known[place] = _GONE
        return
    if job is None:
        if want is None:
            _known[place] = _GONE
            return
        if not any(r["kind"] == KIND and r["job_id"] == jid for r in db.list_takeover(host, store)):
            db.remember_takeover(host, store, KIND, jid, {"ns": ns}, now)  # before the write, like the takeover
        pbs_write.create_prune_job(conn, jid, store, ns, wanted_schedule, want, COMMENT, max_depth=0)
        _known[place] = _Job(wanted_schedule, dict(want), 0)
        return
    current = _Job.of(job)
    if current.schedule != wanted_schedule:
        pbs_write.set_job_schedule(conn, "prune", jid, wanted_schedule)
        current = _Job(wanted_schedule, current.keep, current.depth)
        _known[place] = current
    if want is not None and (dict(current.keep) != want or current.depth != 0):
        pbs_write.set_own_prune_retention(conn, jid, want, max_depth=0)
        current = _Job(wanted_schedule, dict(want), 0)
    _known[place] = current


def _datastore(
    host: str,
    store: str,
    now: datetime,
    tz: ZoneInfo,
    inp: _Inputs | None,
    stored: Mapping[tuple[str, str], Mapping[str, Any]],
    *,
    held: bool = True,
) -> None:
    """Push (or create, change, delete) the emergency jobs of one datastore."""
    wanted_schedule = schedule(now, tz)
    remembered = [r for r in db.list_takeover(host, store) if r["kind"] == KIND]
    todo: list[tuple[Place, dict[str, int] | None]] = []
    for ns in sorted(_namespaces(host, store, inp, stored, remembered)):
        place = (host, store, ns)
        want = _wanted(place, inp)
        if place in _known:
            known = _known[place]
        else:
            row = stored.get((host, job_id(store, ns)))
            known = _Job.of(row) if row is not None else _GONE
        if known is not None and known.foreign:
            _warn(
                ("foreign", *place), f"prune job {job_id(store, ns)} on {host}/{store} is not marked; left alone", now
            )
            continue
        if _needs_write(want, known, wanted_schedule):
            todo.append((place, want))
    if not todo:
        return
    if held and _hold.get((host, store), now) > now:
        return
    conn = executor.connection_for(host)
    if conn is None:
        _warn(("conn", host, store), f"emergency prune on {host}/{store}: no PBS connection with a token", now)
        return
    try:
        live = _live_jobs(conn, store)
    except Exception as exc:
        _hold[(host, store)] = now + RETRY_AFTER
        _warn(("read", host, store), f"emergency prune on {host}/{store}: reading the prune jobs failed: "
              f"{executor.short(exc)}", now)  # fmt: skip
        return
    for place, want in todo:
        jid = job_id(store, place[2])
        try:
            _apply(conn, place, want, live.get(jid), wanted_schedule, now)
        except (APIError, ValueError) as exc:
            _known.pop(place, None)  # read again next time
            if not _digest_changed(exc):
                _hold[(host, store)] = now + RETRY_AFTER
            _warn(("write", *place), f"emergency prune job {jid} on {host}/{store}: {executor.short(exc)}", now)
            if not _digest_changed(exc) and isinstance(exc, APIError) and exc.status is None:
                return  # the PBS does not answer: the other jobs of it wait as well


def _hosts() -> dict[int, str]:
    return {c["id"]: job_view.pbs_host(c["api_url"]) for c in db.list_pbs_connections()}


def _active() -> list[dict[str, Any]]:
    return [d for d in db.list_conductor_datastores() if d.get("mode") == "active"]


def _stopped(now: datetime) -> bool:
    return observer._switches(now)[1]


# --- the entry points ---------------------------------------------------------------------------


def push(now: datetime) -> None:
    """Keep every active datastore's emergency jobs 7 days ahead (see the module docstring). Never raises
    for a PBS or a datastore; one push at a time (in-process lock and a pg advisory lock)."""
    global _stop_logged
    with _lock:
        active = _active()
        if not active:
            return
        with db.advisory_lock(LOCK_ID) as lock:
            if not lock.acquired:
                return
            hosts = _hosts()
            try:
                notify_runs(active, hosts, now)
            except Exception:
                logger.exception("Conductor: looking for emergency prune runs failed")
            if _stopped(now):
                if not _stop_logged:
                    logger.info("Conductor: global stop - the emergency prune jobs are no longer pushed")
                    _stop_logged = True
                return
            _stop_logged = False
            tz = ZoneInfo(DEFAULT_TIMEZONE)
            inp = _inputs(hosts)
            stored = _stored_jobs(hosts)
            for row in active:
                host, store = row["pbs_host"], row["store"]
                try:
                    _datastore(host, store, now, tz, inp, stored)
                except Exception as exc:
                    _warn(("datastore", host, store), f"emergency prune on {host}/{store} failed: {exc}", now)


def ensure(pbs_host: str, store: str, now: datetime) -> None:
    """Create Sentinel's emergency prune jobs of the datastore (the takeover, before the switch to active).
    Never raises: a job that could not be created now is created by the next push."""
    try:
        with _lock, db.advisory_lock(LOCK_ID) as lock:
            if not lock.acquired:
                logger.info("Conductor: emergency prune of %s/%s left to the next push (busy)", pbs_host, store)
                return
            hosts = _hosts()
            _datastore(pbs_host, store, now, ZoneInfo(DEFAULT_TIMEZONE), _inputs(hosts), _stored_jobs(hosts),
                       held=False)  # fmt: skip
    except Exception:
        logger.exception("Conductor: creating the emergency prune jobs of %s/%s failed", pbs_host, store)


def remove(pbs_host: str, store: str) -> None:
    """Delete Sentinel's emergency prune jobs of the datastore (the hand-back): every job it remembers and
    every job on the PBS with the emergency id AND the mark. A job without the mark is never deleted (the
    writer refuses it as well). A job that could not be deleted stays remembered (a later hand-back tries
    again). Never raises."""
    now = datetime.now(UTC)
    try:
        with _lock:
            for place in [p for p in _known if p[:2] == (pbs_host, store)]:
                del _known[place]
            rows = [r for r in db.list_takeover(pbs_host, store) if r["kind"] == KIND]
            conn = executor.connection_for(pbs_host)
            if conn is None:
                if rows:
                    logger.warning("Conductor: emergency prune jobs of %s/%s not removed: no connection",
                                   pbs_host, store)  # fmt: skip
                return
            try:
                live: dict[str, dict[str, Any]] | None = _live_jobs(conn, store)
            except Exception as exc:
                logger.warning("Conductor: reading the prune jobs of %s/%s failed: %s", pbs_host, store,
                               executor.short(exc))  # fmt: skip
                live = None
            ids = {str(r["job_id"]) for r in rows}
            if live is not None:
                ids |= {jid for jid, job in live.items() if is_emergency_job(job)}
            for jid in sorted(ids):
                job = None if live is None else live.get(jid)
                if live is not None and (job is None or not _ours(job)):
                    if job is not None:
                        logger.warning("Conductor: prune job %s on %s/%s no longer carries the mark; left alone",
                                       jid, pbs_host, store)  # fmt: skip
                    _close_rows(pbs_host, store, jid, now)
                    continue
                try:
                    pbs_write.delete_own_job(conn, "prune", jid)
                except (APIError, ValueError) as exc:
                    logger.warning("Conductor: emergency prune job %s on %s/%s not deleted: %s", jid, pbs_host,
                                   store, executor.short(exc))  # fmt: skip
                    continue
                _close_rows(pbs_host, store, jid, now)
    except Exception:
        logger.exception("Conductor: removing the emergency prune jobs of %s/%s failed", pbs_host, store)


def notify_runs(active: list[Mapping[str, Any]], hosts: Mapping[int, str], now: datetime) -> None:
    """One notification per emergency prune run (`fired_since`) on an active datastore whose enabled prune
    jobs (stored configuration) are all Sentinel's emergency jobs, looked for since the datastore became
    active (at most `NOTIFY_DAYS` back; the notification is deduplicated per run in the database)."""
    enabled: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for row in db.list_pbs_jobs("prune"):
        host = hosts.get(row["owner_id"])
        if host and row["enabled"] and str(row["schedule"] or "").strip():
            enabled.setdefault((host, row["store"]), []).append({"id": row["job_id"], "comment": row["comment"]})
    watched = {}
    for row in active:
        key = (row["pbs_host"], row["store"])
        jobs = enabled.get(key, [])
        if jobs and all(is_emergency_job(j) for j in jobs):
            since = max(row.get("active_since") or now, now - timedelta(days=NOTIFY_DAYS))
            watched[key] = since
    if not watched:
        return
    ids = [pid for pid, host in hosts.items() if host in {k[0] for k in watched}]
    seen: set[tuple[str, str]] = set()
    history = []
    for row in db.list_pbs_tasks(ids, min(watched.values())):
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
