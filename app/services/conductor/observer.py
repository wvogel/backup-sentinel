"""The conductor's observer: the complete `State` the planner gets every cycle.

Everything comes from the database (what the hourly sync stored, what
Backup Sentinel started itself, the operator's switches) except what runs right now:
one read of the running tasks and of the datastores' maintenance mode per
physical PBS, and per cluster in a conductor mode its running vzdump tasks
(the cached read the cluster page shares) and its recent task list (guest
starts and stops, for the dirty bitmap). Only GET requests: nothing here
changes anything on PVE or PBS.

Best effort, isolated: a server that cannot be read makes what it holds
unknown (a PBS's datastores `known=False`, a cluster's nodes offline) and is
left alone for a while; a state change is logged once, not every minute.
"""

from __future__ import annotations

import logging
import statistics
import threading
import time as _time
import urllib.error
from bisect import bisect_left
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app import db
from app.config import DEFAULT_TIMEZONE
from app.services import job_view, pve_tasks
from app.services.api_client import APIError, quiet_reads
from app.services.backup_location import connection_location
from app.services.conductor import (
    app_defaults,
    cadence,
    gc_request,
    job_retention,
    maintenance,
    offsite_ids,
    offsite_observe,
    page,
    pbs_release,
    planner,
    proposal_store,
    restore_gate,
)
from app.services.conductor import estimates as by_size
from app.services.conductor import settings as chain
from app.services.conductor.model import (
    BackupRequest,
    Cluster,
    Copy,
    Datastore,
    DsKey,
    GroupKey,
    Guest,
    Node,
    RequestProtection,
    RestoreWant,
    Route,
    Snap,
    State,
    Task,
)
from app.services.conductor.prefill import KEEP_KEYS
from app.services.conductor.settings import GuestPlan, in_window, next_window_start
from app.services.pbs import (
    fetch_datastore_maintenance,
    fetch_gc_status,
    fetch_group_snapshots,
    fetch_running_tasks,
    may_list_all_tasks,
)
from app.services.proxmox import PowerTasks, fetch_guest_power_tasks
from app.services.proxmox_progress import running_backups

logger = logging.getLogger(__name__)

__all__ = ["APIError", "Observation", "observe", "observe_full"]

# How far back the stored PBS task history is read (it is kept 35 days).
HISTORY_DAYS = chain.HISTORY_DAYS
# Backup durations for the estimates: the last full read may be months old.
DURATION_DAYS = 180
# After a failure: wait 1 h, doubling per further failure, at most a day.
BACKOFF_FIRST = timedelta(hours=1)
BACKOFF_CAP = timedelta(hours=24)
# A server that did not answer is asked again after this long.
RETRY_AFTER_S = 300.0
# Whether a token may see all tasks hardly changes: asked once an hour.
RIGHTS_TTL_S = 3600.0
# A PBS backup task belongs to the snapshot whose time lies this close to its start.
_SNAP_TASK_SLACK = timedelta(minutes=2)
# What only a sync changes (history, snapshots, backup durations) is read from
# the database again when a sync stored something new, at the latest after this.
STORED_TTL_S = 600.0
# Failed backups are counted since the backup day began: this much is kept at hand.
FAILURE_DAYS = 8
# A datastore whose snapshots were not listed with their verification yet: no verify for now.
NOT_READY_HOLD = timedelta(hours=1)
_NEVER = datetime.min.replace(tzinfo=UTC)
Place = tuple[str, str, str]  # (pbs_host, store, ns): a namespace of a datastore
# A switch without a limit holds until someone says "continue".
_FOREVER = datetime.max.replace(tzinfo=UTC)
# Provenance mismatch: an own verify ended OK, yet PBS shows no snapshot of the
# group verified by it: no verify of the group until this long after its end.
MISMATCH_HOLD = timedelta(hours=24)
# An own OK verify PBS skipped entirely (nothing was due by PBS's rule): the group is held back silently this
# long after its end - no alarm, but no no-op verify every other tick either.
QUIET_HOLD = timedelta(hours=6)


@dataclass(frozen=True)
class Observation:
    """The planner's state plus what the dry run needs to estimate ends."""

    state: State
    verify_est_s: Mapping[GroupKey, int] = field(default_factory=dict)  # last successful verify of the group
    gc_est_s: Mapping[DsKey, int] = field(default_factory=dict)  # last successful GC of the datastore
    # group -> {snapshot time: when its verification on this datastore failed}
    verify_failed: Mapping[GroupKey, Mapping[datetime, datetime]] = field(default_factory=dict)
    # Datastores with groups whose verification was not listed yet (after the
    # upgrade, until the next sync of that registration): no verify for those groups.
    verify_not_ready: frozenset[DsKey] = frozenset()
    # Groups an own verify ended OK for that the refreshed listing still does not show verified here.
    verify_mismatch: frozenset[GroupKey] = frozenset()
    # (group, snapshot time) an OWN verify found failed, from PBS's answer after it ended: a corrupt snapshot.
    # Informational: the alarm is raised by the executor's settle (it reads the group right after the task ended;
    # this fresh answer is skipped whenever the stored listing already names the verify).
    verify_corrupt: frozenset[tuple[GroupKey, datetime]] = frozenset()


# The clusters a finished round has observed (empty after a restart: `_not_ready` is not to be trusted then).
_observed: frozenset[int] = frozenset()


# --- calendar (pure) ---


def _last_at(now: datetime, tz: ZoneInfo, at: time, weekday: int | None = None) -> datetime:
    """The most recent local `at` (on `weekday`, Monday = 0) at or before `now`,
    in UTC. Built in wall-clock time, so 18:30 stays 18:30 across DST."""
    local_day = now.astimezone(tz).date()
    for back in range(8):
        day = local_day - timedelta(days=back)
        if weekday is not None and day.weekday() != weekday:
            continue
        candidate = datetime.combine(day, at, tzinfo=tz).astimezone(UTC)
        if candidate <= now:
            return candidate
    raise AssertionError("unreachable: a week back always has one")


def day_start(now: datetime, tz: ZoneInfo, start_time: time) -> datetime:
    return _last_at(now, tz, start_time)


def night_end_after(start: datetime, tz: ZoneInfo, night_end: time) -> datetime:
    """The first local `night_end` after `start` (the end of that backup day's night window), in UTC."""
    local = start.astimezone(tz)
    for ahead in range(3):
        candidate = datetime.combine(local.date() + timedelta(days=ahead), night_end, tzinfo=tz).astimezone(UTC)
        if candidate > start:
            return candidate
    raise AssertionError("unreachable")


def week_start(now: datetime, tz: ZoneInfo, start_time: time, weekly_day: int) -> datetime:
    return _last_at(now, tz, start_time, weekly_day)


def _hhmm(value: str) -> time:
    hours, minutes = str(value).split(":")[:2]
    return time(int(hours), int(minutes))


def cycle_start(now: datetime, tz: ZoneInfo, cycle: list) -> datetime:
    """The most recent start of a route's cycle ([weekday, "HH:MM"])."""
    return _last_at(now, tz, _hhmm(cycle[1]), int(cycle[0]))


def longest_window_s(windows: list[dict]) -> int | None:
    """Length of the longest transfer window in seconds (None: no windows)."""
    longest = None
    for window in windows:
        start = int(window["from"][0]) * 1440 + _hhmm(window["from"][1]).hour * 60 + _hhmm(window["from"][1]).minute
        end = int(window["to"][0]) * 1440 + _hhmm(window["to"][1]).hour * 60 + _hhmm(window["to"][1]).minute
        if end <= start:
            end += 7 * 1440
        longest = max(longest or 0, (end - start) * 60)
    return longest


def backoff_until(runs: Iterable[tuple[datetime, datetime | None, bool | None]]) -> datetime | None:
    """Not before when after the trailing failures of (start, end, ok) runs:
    1 h after the last failure's end, doubled per further failure, at most a day.
    None when the last finished run succeeded (or there is none)."""
    finished = sorted((r for r in runs if r[1] is not None and r[2] is not None), key=lambda r: r[0])
    failures = 0
    for _start, _end, ok in reversed(finished):
        if ok:
            break
        failures += 1
    if not failures:
        return None
    delay = min(BACKOFF_FIRST * 2 ** (failures - 1), BACKOFF_CAP)
    return finished[-1][1] + delay


# --- server health: back-off and one log line per change ---


class _Health:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._retry_at: dict[Any, float] = {}
        self._down: dict[Any, str] = {}
        self._rights: dict[int, tuple[float, bool]] = {}

    def reset(self) -> None:
        with self._lock:
            self._retry_at.clear()
            self._down.clear()
            self._rights.clear()

    def down_now(self) -> dict[Any, str]:
        with self._lock:
            return dict(self._down)

    def waiting(self, key: Any) -> bool:
        with self._lock:
            return _time.monotonic() < self._retry_at.get(key, 0.0)

    def up(self, key: Any, label: str) -> None:
        with self._lock:
            was = self._down.pop(key, None)
            self._retry_at.pop(key, None)
        if was is not None:
            logger.info("Conductor: %s answers again", label)

    def down(self, key: Any, label: str, reason: str) -> None:
        with self._lock:
            was = self._down.get(key)
            self._down[key] = reason
            self._retry_at[key] = _time.monotonic() + RETRY_AFTER_S
        if was is None:
            logger.warning("Conductor: %s cannot be observed (%s); what it holds counts as unknown", label, reason)

    def rights(self, conn: Mapping[str, Any]) -> bool:
        """Whether the connection's token sees every user's tasks (cached)."""
        with self._lock:
            hit = self._rights.get(conn["id"])
        if hit and _time.monotonic() - hit[0] < RIGHTS_TTL_S:
            return hit[1]
        allowed = may_list_all_tasks(dict(conn))
        with self._lock:
            self._rights[conn["id"]] = (_time.monotonic(), allowed)
        return allowed


_health = _Health()
# The datastores whose verification state was not listed yet, as of the last observation.
_not_ready: frozenset[DsKey] = frozenset()
# The groups whose last own verify failed and which have not changed since (`failed_verify_unchanged`), as of the
# last observation: for the Run tab's notes (the rule itself is derived from the database every tick).
_unchanged: frozenset[GroupKey] = frozenset()
# Datastores the last observation left unknown although their PBS answered
# (maintenance mode, configuration unreadable) -> why; per finished own verify
# (task id) its group's snapshots as PBS listed them after it ended, and when such
# a read is tried again after one failed (per host or per task, see
# `_read_own_verifies`). All written under `_state_lock`.
_state_lock = threading.Lock()
_ds_down: dict[DsKey, str] = {}
_fresh: dict[int, list[dict[str, Any]]] = {}
_fresh_retry: dict[tuple, float] = {}  # ("host", host) / ("task", own task id) -> try again at
_warned: set[tuple[str, str]] = set()  # (host, error type) of an unreadable own-verify read, logged


def unreadable() -> dict[Any, str]:
    """What the last observations could not read, for the cluster page (no API
    call): ("pbs", host) / ("pve", cluster id) / ("node", cluster id, name) /
    ("datastore", host, store) → why."""
    with _state_lock:
        stores = {("datastore", *key): why for key, why in _ds_down.items()}
    return {**_health.down_now(), **stores}


def observed_clusters() -> frozenset[int]:
    """Clusters a finished observation round has covered since the start."""
    return _observed


def verify_not_ready() -> frozenset[DsKey]:
    """Datastores with groups whose verification was not listed yet (last observation)."""
    return _not_ready


def verify_unchanged() -> frozenset[GroupKey]:
    """Groups not verified again: their last own verify failed and nothing changed since (last observation)."""
    return _unchanged


# A verification of the group this long after the failed own verify ended is someone else's (or a later one).
_CHANGE_SLACK = timedelta(minutes=1)


def _group_changed(row: Mapping[str, Any], snaps: Iterable[Snap]) -> bool:
    """Whether a group changed since a failed own verify (`row`, with the group's backup times as PBS listed them
    right after it, `group_snapshots`): a finished snapshot made after the verify started (new: the verify took
    the group's snapshots when it started, so it has not read this one - also when PBS listed it right after the
    verify, e.g. as a backup still running then), a snapshot older than the verify's start listed then and gone
    now (removed), or a verification
    of a snapshot - ok or failed - after the verify ended (someone verified it, or PBS's state changed)."""
    before = {int(t) for t in row["group_snapshots"]}
    start, end = row["started_at"], row["ended_at"]
    done = [s for s in snaps if s.ended is not None]
    listed = {int(s.time.timestamp()) for s in done}
    if any(s.time >= start for s in done):
        return True
    if any(t not in listed for t in before if t < start.timestamp()):
        return True
    later = end + _CHANGE_SLACK
    return any((s.verified is not None and s.verified > later)
               or (s.verify_failed_at is not None and s.verify_failed_at > later) for s in done)  # fmt: skip


def failed_verify_unchanged(
    own_rows: Iterable[Mapping[str, Any]], snaps: Mapping[GroupKey, tuple[Snap, ...]]
) -> frozenset[GroupKey]:
    """The groups whose LAST own verify with a result (it ran on PBS: a UPID; ok True or False, not aborted)
    failed and that have not changed since (`_group_changed`): no verify of them is started again (a verify that
    fails deterministically, e.g. a snapshot directory without a manifest, would fail again). From the own-task
    rows and the stored listing only, so it survives a restart. A failed verify whose group listing could not be
    read after it (`group_snapshots` None) holds nothing: the back-off alone applies."""
    latest: dict[GroupKey, Mapping[str, Any]] = {}
    for row in own_rows:
        if row["kind"] != "verify" or not row["grp"] or not row["upid"] or row["ended_at"] is None or row["ok"] is None:
            continue
        key = (row["pbs_host"], row["store"], row["ns"] or "", row["grp"])
        if key not in latest or row["started_at"] > latest[key]["started_at"]:
            latest[key] = row
    return frozenset(
        key
        for key, row in latest.items()
        if row["ok"] is False and row.get("group_snapshots") is not None and not _group_changed(row, snaps.get(key, ()))
    )


class _Once:
    """Log a failure once per key and message (with its traceback), and its end once."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last: dict[Any, str] = {}

    def reset(self) -> None:
        with self._lock:
            self._last.clear()

    def failed(self, key: Any, what: str, exc: BaseException) -> None:
        message = f"{type(exc).__name__}: {exc}"
        with self._lock:
            known = self._last.get(key) == message
            self._last[key] = message
        if not known:
            logger.exception("Conductor: %s failed; left out until it works again", what)

    def ok(self, key: Any, what: str) -> None:
        with self._lock:
            was = self._last.pop(key, None)
        if was is not None:
            logger.info("Conductor: %s works again", what)

    def note(self, key: Any, active: bool, message: str) -> None:
        """A condition logged (INFO) once when it starts; forgotten when it ends."""
        with self._lock:
            known = key in self._last
            if active:
                self._last[key] = message
            else:
                self._last.pop(key, None)
        if active and not known:
            logger.info("Conductor: %s", message)


_once = _Once()


# --- what only a sync changes: read again when the data changed ---


@dataclass
class _History:
    """The stored PBS task history, one row per task even when a PBS is registered twice."""

    rows: list[dict[str, Any]]
    by_kind: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    sync_by_store: dict[DsKey, list[dict[str, Any]]] = field(default_factory=dict)
    upids: dict[str, list[str]] = field(default_factory=dict)  # host -> UPIDs of its tasks

    def __post_init__(self) -> None:
        for row in self.rows:
            self.by_kind.setdefault(row["kind"], []).append(row)
            self.upids.setdefault(row["host"], []).append(row["upid"])
            if row["kind"] == "sync":
                self.sync_by_store.setdefault((row["host"], row["store"]), []).append(row)

    def of(self, kind: str) -> list[dict[str, Any]]:
        return self.by_kind.get(kind, [])


@dataclass
class _Stored:
    key: tuple
    built: float
    history: _History
    snapshot_rows: list[dict[str, Any]]
    events: list[dict[str, Any]]
    durations: dict[int, list[dict[str, Any]]]
    failures: list[dict[str, Any]]
    # The PBS's GC status of datastores the history shows no GC for (filled on first use, under _stored_lock).
    gc_status: dict[DsKey, datetime | None] = field(default_factory=dict)


_stored_lock = threading.Lock()
_stored: _Stored | None = None


def invalidate() -> None:
    """Forget the cached stored data: the next observation reads it again."""
    global _stored
    with _stored_lock:
        _stored = None


def reset() -> None:
    """Forget back-offs, cached rights, logged states and stored data (tests)."""
    global _not_ready, _observed, _unchanged
    _health.reset()
    _once.reset()
    _not_ready = frozenset()
    _unchanged = frozenset()
    _observed = frozenset()
    _ambiguous_logged.clear()
    _recent.clear()  # stage 3
    _unsettled_since.clear()
    with _state_lock:
        _ds_down.clear()
        _fresh.clear()
        _fresh_retry.clear()
        _warned.clear()
    invalidate()


def _history(pbs_ids: list[int], hosts: Mapping[int, str], now: datetime) -> _History:
    seen: set[tuple[str, str]] = set()
    rows = []
    for row in db.list_pbs_tasks(pbs_ids, now - timedelta(days=HISTORY_DAYS)):
        host = hosts.get(row["pbs_id"])
        if not host or (host, row["upid"]) in seen:
            continue
        seen.add((host, row["upid"]))
        rows.append({**row, "host": host})
    return _History(rows)


def _load_stored(
    now: datetime, stores: set[DsKey], observed_ids: list[int], snapshot_ids: list[int], hosts: Mapping[int, str],
    cluster_ids: list[int],
) -> _Stored:  # fmt: skip
    """History, snapshots, backup states, durations and failures: from the
    cache while no sync stored anything new (one small query to tell) and the
    cache is younger than STORED_TTL_S, else read again."""
    global _stored
    key = (
        db.conductor_generation(),
        frozenset(stores),
        tuple(sorted(observed_ids)),
        tuple(sorted(snapshot_ids)),
        tuple(sorted(cluster_ids)),
    )
    with _stored_lock:
        hit = _stored
    if hit is not None and hit.key == key and _time.monotonic() - hit.built < STORED_TTL_S:
        return hit
    snapshot_rows = db.list_pbs_snapshots(snapshot_ids)
    vmids = {int(r["backup_id"]) for r in snapshot_rows if str(r["backup_id"]).isdigit()}
    oldest = min((int(r["backup_time"]) for r in snapshot_rows), default=None)
    events = (
        db.list_snapshot_states(vmids, datetime.fromtimestamp(oldest, UTC) - timedelta(minutes=1))
        if oldest is not None
        else []
    )
    durations: dict[int, list[dict[str, Any]]] = {
        cid: db.list_backup_durations(cid, now - timedelta(days=DURATION_DAYS)) for cid in cluster_ids
    }
    fresh = _Stored(
        key=key,
        built=_time.monotonic(),
        history=_history(observed_ids, hosts, now),
        snapshot_rows=snapshot_rows,
        events=events,
        durations=durations,
        failures=db.list_backup_failures(cluster_ids, now - timedelta(days=FAILURE_DAYS)),
    )
    with _stored_lock:
        _stored = fresh
    return fresh


# --- reading what runs now ---


def _read_pbs(host: str, conns: list[Mapping[str, Any]]) -> list[dict[str, Any]] | None:
    """Running tasks of one physical PBS through the first registration that
    may list all of them; None when none can (unreachable or rights missing)."""
    key = ("pbs", host)
    if _health.waiting(key):
        return None
    reasons = []
    for conn in conns:
        try:
            if not _health.rights(conn):
                reasons.append(f"{conn['name']}: no Sys.Audit on /system/tasks")
                continue
            try:
                tasks = fetch_running_tasks(dict(conn))
            except APIError:
                # One answer that does not come is not an outage: asked once more before the PBS counts as
                # unknown for RETRY_AFTER_S (nothing starts on its datastores meanwhile).
                tasks = fetch_running_tasks(dict(conn))
        except APIError as exc:
            reasons.append(f"{conn['name']}: {exc}")
            continue
        _health.up(key, f"PBS {host}")
        return tasks
    _health.down(key, f"PBS {host}", "; ".join(reasons) or "no registration")
    return None


def _read_maintenance(host: str, conns: list[Mapping[str, Any]]) -> dict[str, str] | None:
    """The datastores of a PBS in maintenance mode (store -> mode) through the
    first registration that answers; None when none does (any failure), and
    then not asked again for RETRY_AFTER_S. Never affects the running tasks."""
    key = ("pbs_config", host)
    label = f"datastore configuration of PBS {host}"
    if _health.waiting(key):
        return None
    reasons = []
    for conn in conns:
        try:
            modes = fetch_datastore_maintenance(dict(conn))
        except Exception as exc:  # whatever fails here, the PBS's running tasks still count
            reasons.append(f"{conn['name']}: {exc}")
            continue
        _health.up(key, label)
        return modes
    _health.down(key, label, "; ".join(reasons) or "no registration")
    return None


def _gc_status(stored: _Stored, key: DsKey, conns: list[Mapping[str, Any]]) -> datetime | None:
    """End of the datastore's last successful GC as the PBS reports it, cached
    with the stored part (asked once per refresh of it; a failed read counts as none)."""
    with _stored_lock:
        if key in stored.gc_status:
            return stored.gc_status[key]
    value = None
    for conn in conns:
        try:
            value = fetch_gc_status(dict(conn), key[1])
            break
        except APIError as exc:
            logger.debug("GC status of %s on %s unreadable: %s", key[1], conn["name"], exc)
    with _stored_lock:
        stored.gc_status[key] = value
    return value


@dataclass
class _ClusterRead:
    vzdump: dict[int, dict[str, Any]]  # vmid -> running backup (on the nodes read)
    readable: set[str]  # nodes whose running backups were read
    power: PowerTasks | None  # None: not readable


def _read_cluster(cluster: Mapping[str, Any], online: list[str]) -> _ClusterRead:
    """Running backups on the cluster's online nodes. A node whose task list
    fails is left out (offline for the planner) and asked again after a while;
    the other nodes stay observable."""
    cid = cluster["id"]
    if not (cluster.get("api_user") and cluster.get("token_id") and cluster.get("token_secret")):
        _health.down(("pve", cid), f"cluster {cluster['name']}", "not registered")
        return _ClusterRead({}, set(), None)
    _health.up(("pve", cid), f"cluster {cluster['name']}")
    ask = [n for n in online if not _health.waiting(("node", cid, n))]
    if not ask:
        return _ClusterRead({}, set(), None)
    progress, failed = running_backups(dict(cluster), ask)
    for node in ask:
        label = f"node {node} of cluster {cluster['name']}"
        if node in failed:
            _health.down(("node", cid, node), label, "its running backups cannot be read")
        else:
            _health.up(("node", cid, node), label)
    readable = set(ask) - failed
    try:
        power = fetch_guest_power_tasks(dict(cluster))
    except APIError as exc:
        logger.debug("Guest start/stop tasks of %s unreadable: %s", cluster["name"], exc)
        power = None
    vzdump = {vmid: item for vmid, item in progress.items() if item.get("node") in readable}
    return _ClusterRead(vzdump, readable, power)


# --- assembling the state ---


def _group(row: Mapping[str, Any]) -> str:
    return f"{'ct' if row.get('guest_type') == 'lxc' else 'vm'}/{row['vmid']}"


def _join_ns(*parts: str) -> str:
    return "/".join(p for p in parts if p)


def _offsite(target: GroupKey, route: Mapping[str, Any]) -> GroupKey | None:
    """Where the route copies the target group: its namespace below the
    route's source namespace lands below the route's target namespace."""
    if (route["src_host"], route["src_store"]) != (target[0], target[1]):
        return None
    src_ns, ns = route["src_ns"] or "", target[2]
    if src_ns and ns != src_ns and not ns.startswith(src_ns + "/"):
        return None
    return (
        route["dst_host"],
        route["dst_store"],
        _join_ns(route["dst_ns"] or "", ns[len(src_ns) :].strip("/")),
        target[3],
    )


def _under(ns: str, parent: str) -> bool:
    return not parent or ns == parent or ns.startswith(parent + "/")


def _duration(row: Mapping[str, Any]) -> int:
    return max(0, int((row["ended"] - row["started"]).total_seconds()))


def _latest_ok(rows: Iterable[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    done = [r for r in rows if r["ok"] and r["ended"] is not None]
    return max(done, key=lambda r: r["ended"]) if done else None


def upid_node(upid: str | None) -> str | None:
    """The node a task ran on, from its UPID ("UPID:<node>:…"); None if unparsable."""
    parts = str(upid or "").split(":")
    return parts[1] if len(parts) > 6 and parts[0] == "UPID" and parts[1] else None


def _upid_started(upid: str | None) -> datetime | None:
    parts = str(upid or "").split(":")
    try:
        return datetime.fromtimestamp(int(parts[5], 16), UTC) if len(parts) > 6 and parts[0] == "UPID" else None
    except ValueError, OSError:
        return None


def pbs_nodes(upids_by_host: Mapping[str, Iterable[str]]) -> dict[str, str]:
    """host → the PBS's own node name: the node most of the tasks listed on it ran on."""
    result = {}
    for host, upids in upids_by_host.items():
        counts: dict[str, int] = {}
        for upid in upids:
            node = upid_node(upid)
            if node:
                counts[node] = counts.get(node, 0) + 1
        if counts:
            result[host] = max(sorted(counts), key=lambda n: counts[n])
    return result


def verified_here(state: str | None, upid: str | None, own_node: str | None, pull_target: bool) -> bool:
    """Whether a snapshot counts as verified ON its datastore. A pull copies
    the source manifest's verification, so the verify task's node must be this
    PBS's node. Unknown provenance: verified on a pure backup target (only
    there can it have been verified), not on a datastore a sync writes into."""
    if state != "ok":
        return False  # never verified, or the verification failed
    node = upid_node(upid)
    if node is None or own_node is None:
        return not pull_target
    return node == own_node


@dataclass
class _SnapContext:
    """What `_snapshots` needs besides the rows."""

    stores: set[DsKey]
    hosts: Mapping[int, str]
    conns: list[Mapping[str, Any]]
    readable: set[str]  # PBS hosts whose running tasks were read now
    running: list[Task]
    # namespace a sync writes into (see `pull_namespaces`) -> the hosts it pulls from
    pulled_from: Mapping[Place, set[str]]
    own_nodes: Mapping[str, str]


@dataclass
class _Snapshots:
    snaps: dict[GroupKey, tuple[Snap, ...]]
    verify_failed: dict[GroupKey, dict[datetime, datetime]]
    held: set[GroupKey]  # verification unknown (row not relisted since the column exists)


def _snapshots(stored: _Stored, ctx: _SnapContext) -> _Snapshots:
    """Every snapshot on the given datastores (any guest, known or not).

    `ended` is None only for a snapshot still being written: unfinished in the
    stored listing AND its group's backup seen running now (or, on a PBS that
    cannot be read, unfinished as listed; or in a namespace a pull writes into,
    where an aborted pull leaves such a row behind). A finished one — or an unfinished
    one whose backup no longer runs on a readable PBS (it ended since the
    last sync) — ends when its PBS backup task ended, else after the logged
    duration, else at its own time. A running backup the listing does not
    show yet gets a snapshot at its start. `verified` only for a verification
    on this datastore (see `verified_here`)."""
    history = stored.history
    synced = {c["id"]: c.get("last_sync_at") or _NEVER for c in ctx.conns}

    def rank(row: Mapping[str, Any]) -> tuple:
        """Which registration's row describes a snapshot: a finished one over an
        unfinished one, one listed with its verification over a stale one, the
        more recently synced registration, then the lower id (deterministic)."""
        return (
            bool(row["finished"]),
            bool(row.get("verify_listed")),
            synced.get(row["pbs_id"], _NEVER),
            -row["pbs_id"],
        )

    rows: dict[GroupKey, dict[datetime, Mapping[str, Any]]] = {}
    for row in stored.snapshot_rows:
        host = ctx.hosts.get(row["pbs_id"])
        if (host, row["store"]) not in ctx.stores:
            continue
        key = (host, row["store"], row["ns"], f"{row['backup_type']}/{row['backup_id']}")
        at = datetime.fromtimestamp(int(row["backup_time"]), UTC)
        seen = rows.setdefault(key, {})
        # Two registrations of one PBS list the same snapshot: see `rank`.
        if at not in seen or rank(row) > rank(seen[at]):
            seen[at] = row
    # PBS names no namespace in a backup task's id ("store:vm/100" in any namespace). A backup task without one
    # is the group's in the ONE namespace of its datastore that lists a snapshot of the group at the task's
    # start; with none or several it stays where PBS put it (the root namespace). A namespace a pull writes into
    # is not asked: its snapshot is a copy with the original's time, and it outlives the original once the
    # source prunes - the copy alone would then pass for the place the backup wrote to.
    listed: dict[tuple[str, str, str], list[GroupKey]] = {}
    for key in rows:
        listed.setdefault((key[0], key[1], key[3]), []).append(key)

    times: dict[GroupKey, list[datetime]] = {}  # a group's snapshot times in order, sorted when first asked

    def ns_of(host: str, store: str, ns: str, group: str, started: datetime) -> str:
        if ns:
            return ns
        near = []
        for k in listed.get((host, store, group), ()):
            if k[:3] in ctx.pulled_from:
                continue
            if k not in times:
                times[k] = sorted(rows[k])
            at = bisect_left(times[k], started - _SNAP_TASK_SLACK)  # asked for every backup of the history
            if at < len(times[k]) and times[k][at] <= started + _SNAP_TASK_SLACK:
                near.append(k[2])
        return near[0] if len(near) == 1 else ""

    running_groups: set[GroupKey] = set()
    for task in ctx.running:
        if task.kind != "backup" or (task.ds[0], task.ds[1]) not in ctx.stores or not task.group:
            continue
        key = (*task.ds, ns_of(*task.ds, task.ns, task.group, task.started), task.group)
        running_groups.add(key)
        # Limit: a dead unfinished row plus a retry of the same group shows two
        # snapshots in progress until the next sync relists the group.
        if not any(at >= task.started - _SNAP_TASK_SLACK for at in rows.get(key, {})):
            rows.setdefault(key, {})[task.started] = {"finished": False, "encrypted": None, "protected": False}

    # A row stored before the verification was listed (migration 22's marker
    # still false) has an UNKNOWN verification: its group gets no verify yet.
    held = {
        key
        for key, by_time in rows.items()
        if any(r["finished"] and not r.get("verify_listed") for r in by_time.values())
    }

    places: dict[str, tuple[str, str, str]] = {}
    namespaces = {(k[0], k[1], k[2]) for k in rows}
    for conn in ctx.conns:
        host = ctx.hosts.get(conn["id"])
        for h, store, ns in namespaces:
            if h == host:
                places[connection_location(conn, store, ns)] = (h, store, ns)
    events: dict[tuple[GroupKey, datetime], Mapping[str, Any]] = {}
    for event in stored.events:
        for location in event["locations"] or ():
            place = places.get(location)
            if place:
                events[((*place, _group(event)), event["started_at"].replace(second=0, microsecond=0))] = event

    backups: dict[GroupKey, list[Mapping[str, Any]]] = {}
    failed_backups: dict[GroupKey, list[Mapping[str, Any]]] = {}
    for row in history.of("backup"):
        if row["ended"] is not None and row["group"]:
            ns = ns_of(row["host"], row["store"], row["ns"] or "", row["group"], row["started"])
            place = (row["host"], row["store"], ns, row["group"])
            (backups if row["ok"] else failed_backups).setdefault(place, []).append(row)
    verifies: dict[DsKey, list[Mapping[str, Any]]] = {}
    verify_ends: dict[tuple[str, str], datetime] = {}
    for row in history.of("verify"):
        if row["ended"] is not None:
            verify_ends[(row["host"], row["upid"])] = row["ended"]
            if row["ok"]:
                verifies.setdefault((row["host"], row["store"]), []).append(row)

    def local_verifies(key: GroupKey, after: datetime) -> list[datetime]:
        """Ends of successful verifies of the group (or the whole datastore) on its PBS started after `after`."""
        return [
            r["ended"]
            for r in verifies.get((key[0], key[1]), ())
            if r["started"] >= after and (not r["group"] or (r["ns"], r["group"]) == (key[2], key[3]))
        ]

    def verified_at(key: GroupKey, at: datetime, upid: str | None) -> datetime:
        """The end of the verify task the manifest names, else of the latest
        local verify after the snapshot, else the task's start, else the snapshot."""
        if upid and (key[0], upid) in verify_ends:
            return verify_ends[(key[0], upid)]
        return max(local_verifies(key, at), default=None) or _upid_started(upid) or at

    def arrived(key: GroupKey, done: datetime) -> datetime:
        """When a pulled copy arrived: the end of the first successful pull into
        its namespace that STARTED at or after the snapshot was complete on the
        source (`done`); without one, `done`."""
        pulls = [
            r
            for r in history.sync_by_store.get((key[0], key[1]), ())
            if r["ok"] and r["ended"] is not None and r["started"] >= done and _under(key[2], r["ns"])
        ]
        return min(pulls, key=lambda r: r["started"])["ended"] if pulls else done

    def end_of(key: GroupKey, at: datetime, event: Mapping[str, Any] | None) -> datetime:
        ended = next((r["ended"] for r in backups.get(key, ()) if abs(r["started"] - at) <= _SNAP_TASK_SLACK), None)
        if ended is None and event and event["duration_seconds"]:
            ended = at + timedelta(seconds=int(event["duration_seconds"]))
        return ended or at

    snaps: dict[GroupKey, tuple[Snap, ...]] = {}
    failed: dict[GroupKey, dict[datetime, datetime]] = {}
    for key, by_time in rows.items():
        own = ctx.own_nodes.get(key[0])
        sources = ctx.pulled_from.get(key[:3])
        # Same node name on both ends of a pull: the UPID cannot tell where it was verified.
        ambiguous = sources is not None and own is not None and own in {ctx.own_nodes.get(h) for h in sources}
        out = []
        for at in sorted(by_time):
            row = by_time[at]
            event = events.get((key, at.replace(second=0, microsecond=0)))
            encrypted = row.get("encrypted")
            if encrypted is None and event is not None:
                encrypted = event["encrypted"]
            if not row["finished"] and (key in running_groups or key[0] not in ctx.readable):
                # in progress (or cannot be told)
                out.append(
                    Snap(at, None, None, bool(encrypted), protected=row.get("protected"), size=row.get("size_bytes"))
                )
                continue
            if not row["finished"] and sources is not None and not _task_near(backups.get(key, ()), at):
                # A namespace a pull writes into: an unfinished row is a copy being pulled or what an aborted or
                # failed pull left behind (a directory without a manifest). Its time is the source backup's, so no
                # task tells the two apart: it is no copy until a listing shows it finished.
                out.append(
                    Snap(at, None, None, bool(encrypted), protected=row.get("protected"), size=row.get("size_bytes"))
                )
                continue
            if not row["finished"] and _task_near(failed_backups.get(key, ()), at):
                # A snapshot a failed backup left behind (no running task, the PBS never completed it) is no
                # backup; only without any task that says so does it count as one that finished since the sync.
                if not _task_near(backups.get(key, ()), at):
                    continue
            upid = row.get("verify_upid")
            state = row.get("verify_state")
            verified = None
            if state == "failed":
                failed.setdefault(key, {})[at] = verify_ends.get((key[0], upid or "")) or _upid_started(upid) or at
            elif ambiguous:
                local = local_verifies(key, arrived(key, end_of(key, at, event)))
                verified = max(local) if local and state == "ok" else None
            elif verified_here(state, upid, own, sources is not None):
                verified = verified_at(key, at, upid)
            out.append(
                Snap(
                    at,
                    end_of(key, at, event),
                    verified,
                    bool(encrypted),
                    protected=row.get("protected"),
                    size=row.get("size_bytes"),
                )
            )
        snaps[key] = tuple(out)
    return _Snapshots(snaps, failed, held)


def _task_near(tasks: Iterable[Mapping[str, Any]], at: datetime) -> bool:
    """Whether one of the PBS tasks started at the snapshot's time (within _SNAP_TASK_SLACK)."""
    return any(abs(r["started"] - at) <= _SNAP_TASK_SLACK for r in tasks)


def _estimates(rows: Iterable[Mapping[str, Any]]) -> dict[int, tuple[int, int]]:
    """vmid -> (median of the last up to 5 incremental runs, last full read), seconds."""
    incremental: dict[int, list[int]] = {}
    full: dict[int, int] = {}
    for row in rows:
        if row["full_backup"]:
            full.setdefault(row["vmid"], int(row["duration_seconds"]))
        else:
            incremental.setdefault(row["vmid"], []).append(int(row["duration_seconds"]))
    return {
        vmid: (int(statistics.median(incremental[vmid])) if vmid in incremental else 0, full.get(vmid, 0))
        for vmid in {*incremental, *full}
    }


@dataclass
class _ClusterPart:
    cluster: Cluster
    nodes: list[Node]
    guests: list[Guest]
    tasks: list[Task]  # its running vzdump tasks (datastore filled in later)
    power: PowerTasks | None


def _cluster_settings(row: Mapping[str, Any], settings: Mapping[str, Any], tz: ZoneInfo, now: datetime) -> Cluster:
    start = settings["start_time"] if isinstance(settings["start_time"], time) else _hhmm(settings["start_time"])
    begun = day_start(now, tz, start)
    end = settings.get("night_end")
    end = end if isinstance(end, time) or end is None else _hhmm(end)
    return Cluster(
        id=row["id"],
        mode=settings["mode"],
        day_start=begun,
        week_start=week_start(now, tz, start, int(settings["weekly_day"])),
        pause_until=None,
        stopped=False,
        night_end=night_end_after(begun, tz, end) if end is not None else None,  # stage 3: backups at night only
    )


def _observe_cluster(
    row: Mapping[str, Any],
    settings: Mapping[str, Any],
    tz: ZoneInfo,
    now: datetime,
    hosts: Mapping[int, str],
    routes: Mapping[int, Mapping[str, Any]],
) -> _ClusterPart:
    """The cluster's guests (from the database) and what runs on its nodes now."""
    cid = row["id"]
    cluster = _cluster_settings(row, settings, tz, now)
    node_rows = db.list_nodes(cid)
    read = _read_cluster(row, [n["name"] for n in node_rows if n["status"] == "online"])
    nodes = [Node(cid, n["name"], n["status"] == "online" and n["name"] in read.readable, None) for n in node_rows]

    vm_rows = db.list_cluster_guests(cid)
    plans, targets = page.load_plans(cid, vm_rows, settings)
    by_storage = {t["storage_id"]: t for t in targets}
    guests = []
    for vm in vm_rows:
        plan = plans[vm["vmid"]]
        target, offsite = _places(vm, plan, by_storage, hosts, routes)
        guests.append(
            Guest(
                cluster_id=cid,
                vmid=vm["vmid"],
                group=_group(vm),
                node=vm["node_name"],
                plan=plan,
                target=target,
                offsite=offsite,
                route_id=plan.route_id,
                est_incremental_s=0,  # estimates, attempts and bitmap: from the stored data, later
                est_full_s=0,
                bitmap_intact=False,
                attempts=0,
                needs_attention=False,
                gone=bool(vm.get("gone")),
                hourly_slot=hourly_slot(plan, settings, tz, now),  # stage 3 (D1)
            )
        )
    groups = {g.vmid: g.group for g in guests}
    tasks = []
    for vmid, item in sorted(read.vzdump.items()):
        upid = str(item.get("upid") or "")
        tasks.append(
            Task(
                kind="backup",
                ds=("", ""),  # set by _merge_backups
                ns="",
                group=groups.get(vmid, f"vm/{vmid}"),
                node=str(item.get("node") or ""),
                src=None,
                started=item.get("started_at") or _upid_started(upid) or now,
                ours=False,
                cluster_id=cid,
                upid=upid,
            )
        )
    return _ClusterPart(cluster, nodes, guests, tasks, read.power)


def _places(
    vm: Mapping[str, Any],
    plan: GuestPlan,
    by_storage: Mapping[str, Mapping[str, Any]],
    hosts: Mapping[int, str],
    routes: Mapping[int, Mapping[str, Any]],
) -> tuple[GroupKey | None, GroupKey | None]:
    """(target group, offsite group) of a guest by its resolved plan."""
    target = None
    storage = by_storage.get(plan.storage) if plan.backup and plan.storage and not plan.problem else None
    if storage:
        host = proposal_store.target_host(storage, hosts)
        target = (host, storage["datastore"], storage.get("namespace") or "", _group(vm))
    route = routes.get(plan.route_id) if plan.route_id is not None else None
    return target, (_offsite(target, route) if target and route else None)


def _bitmap_intact(g: Guest, snaps: Mapping[GroupKey, tuple[Snap, ...]], power: PowerTasks | None) -> bool:
    """A last finished backup to the current target that still exists and no
    guest start/stop since — as far as the cluster's task list reaches back."""
    if g.target is None or power is None:
        return False
    last = max((s.time for s in snaps.get(g.target, ()) if s.ended is not None), default=None)
    if last is None or power.oldest is None or power.oldest > last:
        return False
    stopped = power.starts.get(g.vmid)
    return stopped is None or stopped < last


def _pbs_task(t: Mapping[str, Any], host: str, routes: list[Mapping[str, Any]]) -> Task:
    src = None
    if t["kind"] == "sync" and t.get("remote_store"):
        if not t.get("remote"):  # a local sync: from another datastore of the same PBS
            src = (host, t["remote_store"])
        # The route by its remote AND its source datastore: two routes may pull from two datastores of one
        # remote into one target datastore (seen live: the running pull counted at the other source datastore,
        # so the planner planned a second pull beside a verify every minute and the executor refused it).
        for r in routes:
            if (r["dst_host"], r["dst_store"], r["remote_name"] or "", r["src_store"]) == (
                host, t["store"], t.get("remote", ""), t["remote_store"]
            ):  # fmt: skip
                src = (r["src_host"], r["src_store"])
                break
    return Task(
        kind=t["kind"],
        ds=(host, t["store"]),
        ns=t["ns"],
        group=t["group"],
        node="",
        src=src,
        started=t["started"],
        ours=False,
        upid=t["upid"],
        job_id=t.get("job_id") or "",  # stage 4: the sync job a `syncjob` runs
    )


# Limit: a clock skew of more than 2 minutes between PVE and PBS makes the merge
# miss; the backup then holds two slots (conservative).
def _merge_backups(pve: list[Task], pbs: list[Task], guests: list[Guest]) -> list[Task]:
    """One backup is one task. A PVE vzdump of a guest with a known target
    takes the PBS writer of its group on exactly that datastore and namespace
    that started at or after the vzdump (2 minutes slack; a writer PBS lists without a namespace counts for
    a target in one, see below); without a known
    target, any writer of the group. The matched writer is dropped. A vzdump
    with no writer occupies its target datastore (it writes there; the PBS
    may not show it yet) — or none when the target is unknown."""
    targets = {(g.cluster_id, g.group): g.target for g in guests}
    writers = [t for t in pbs if t.kind == "backup"]
    taken: set[int] = set()
    merged = []
    for task in pve:
        target = targets.get((task.cluster_id, task.group))
        free = [i for i, w in enumerate(writers) if i not in taken and w.group == task.group]
        if target is not None:
            # PBS names no namespace in a backup task's id ("store:vm/100" in any namespace): a writer without
            # one on the target's datastore is the target's too, after one that names it.
            free = [
                i
                for i in free
                if writers[i].ds == target[:2]
                and writers[i].ns in (target[2], "")
                and writers[i].started >= task.started - _SNAP_TASK_SLACK
            ]
            # the one that names the namespace first, then the one started nearest to the vzdump (two
            # namespaces of one datastore may back up the same vmid: never the other one's by list order)
            free.sort(key=lambda i: (writers[i].ns != target[2], abs(writers[i].started - task.started)))
        if free:
            taken.add(free[0])
            ds, ns = writers[free[0]].ds, writers[free[0]].ns
            if target is not None:
                ns = target[2]
        elif target is not None:
            ds, ns = (target[0], target[1]), target[2]
        else:
            ds, ns = ("", ""), ""
        merged.append(replace(task, ds=ds, ns=ns))
    rest = [t for t in pbs if t.kind != "backup"] + [w for i, w in enumerate(writers) if i not in taken]
    return merged + rest


# --- what Backup Sentinel did itself and the operator's switches ---

_OWN_KINDS = ("gc", "prune", "verify")


# conductor_tasks.detail of an own task the executor settled without a result (app.services.conductor.executor).
LOST_PREFIX = "lost:"


def lost_task(task: Mapping[str, Any]) -> bool:
    """An own task (a conductor_tasks row) closed as lost: ended, no result, detail "lost: ..."."""
    return task["ended_at"] is not None and task["ok"] is None and str(task["detail"] or "").startswith(LOST_PREFIX)


def _own_row(task: Mapping[str, Any]) -> dict[str, Any]:
    """An own task (conductor_tasks) in the shape of a stored history row."""
    return {
        "id": task["id"],
        "host": task["pbs_host"],
        "store": task["store"],
        "ns": task["ns"] or "",
        "group": task["grp"] or "",
        "kind": task["kind"],
        "upid": task["upid"] or "",
        "started": task["started_at"],
        "ended": task["ended_at"],
        "ok": task["ok"],
        "snapshot_time": task.get("snapshot_time"),
    }


def match_own(
    history_rows: list[Mapping[str, Any]], own_rows: Iterable[Mapping[str, Any]], ns_unnamed: bool = False
) -> list[int | None]:
    """For each own task (same kind as the history rows; keys host, store, ns, group, upid, started) the
    index of the history row that is the same task, else None. An own task is the history's row with the
    same UPID; one without a UPID (a synchronous prune, a start of unknown outcome) is the history's row of
    the same group that started within _SNAP_TASK_SLACK of it; a history row is matched by one own row at
    most. The one matcher of the observer and of the timeline. `ns_unnamed` (backups): PBS writes no namespace
    into a backup task's id ("store:vm/100" in any namespace), so a history row without one is also the own
    task's in a namespace - after the rows that name it."""
    by_upid = {(r["host"], r["upid"]): i for i, r in enumerate(history_rows) if r["upid"]}
    by_group: dict[tuple, list[int]] = {}
    for i, r in enumerate(history_rows):
        by_group.setdefault((r["host"], r["store"], r["ns"], r["group"]), []).append(i)
    taken: set[int] = set()
    matches: list[int | None] = []
    for row in own_rows:
        if row["upid"]:
            same = by_upid.get((row["host"], row["upid"]))
            same = None if same in taken else same
        else:
            places = [(row["host"], row["store"], row["ns"], row["group"])]
            if ns_unnamed and row["ns"]:
                places.append((row["host"], row["store"], "", row["group"]))
            same = None
            for place in places:  # the rows that name the namespace first; of several, the nearest in time
                near = [
                    i
                    for i in by_group.get(place, ())
                    if i not in taken and abs(history_rows[i]["started"] - row["started"]) <= _SNAP_TASK_SLACK
                ]
                if near:
                    same = min(near, key=lambda i: abs(history_rows[i]["started"] - row["started"]))
                    break
        if same is not None:
            taken.add(same)
        matches.append(same)
    return matches


def _with_own(history: _History, own: list[dict[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    """GC, prune and verify rows of the stored history with Backup Sentinel's own tasks
    merged in, one row per task (matching: `match_own`). When both show the task
    finished, PBS's row stands; a finished own row replaces an unfinished history
    row (the history may still show it running)."""
    rows = {kind: list(history.of(kind)) for kind in _OWN_KINDS}
    for kind, kind_rows in rows.items():
        mine = [r for r in own if r["kind"] == kind]
        for row, same in zip(mine, match_own(kind_rows, mine), strict=True):
            if same is None:
                kind_rows.append(row)
            elif row["ended"] is not None and kind_rows[same]["ended"] is None:
                kind_rows[same] = row
    return rows


UNSETTLED_HOLD = timedelta(minutes=5)
# own task id -> when the observer first found it open but no longer running (in memory: a restart starts it
# again, once - at most UNSETTLED_HOLD more)
_unsettled_since: dict[int, datetime] = {}


def _unsettled_own(
    own_rows: Iterable[Mapping[str, Any]],
    tasks: Iterable[Task],
    readable: set[str],
    read_nodes: set[tuple[int, str]],
    now: datetime,
) -> tuple[list[Task], frozenset[GroupKey]]:
    """An own verify or GC still open in conductor_tasks that PBS no longer lists as running: it ENDED since
    the last tick, but the executor settles it only after this tick's plan (engine: observe, plan, act). Its
    effect is not known yet (the overlay of an own verify needs its end, `last_gc_end` the GC's end), so it
    keeps occupying its slot - otherwise the plan, made on the state before the task, starts the same verify
    or GC again (seen live, v3.43.6). Foreign-looking (`ours` False, no UPID): it is never aborted, and the
    executor's settle does not take it for running.

    The same for an own BACKUP (stage 3, seen live v3.43.8): open in conductor_tasks, no longer running on PVE.
    Without it the plan right after its end plans the guest again and the executor holds it as `own_open`.

    An own PULL (stage 4) is not laid in here: once it ended, its line and both ends are free (the executor reads
    them fresh); what the settle still owes is the group's `last_sync` and copy, so offsite_observe holds the
    GROUP of every open own pull (and sync_exec refuses one pulled this cycle, read after the settle).

    Bounded: the FULL occupancy (the node and a backup slot of its target; the verify/GC slot) lasts at most
    UNSETTLED_HOLD from the first tick it was found so, a backup's only while its node was read this tick and no
    PBS writer of its group is counted already (never twice). For a verify/GC only a tick that read its PBS counts
    as finding it so, and one seen running again starts anew: a tick without an answer in the middle of a task
    must not use the hold up before the task ends. A settle that fails longer (status unreadable, a
    start without UPID) must not hold a node or a datastore: after that a backup occupies only its guest (the
    returned groups; the planner starts no backup of it), a verify/GC nothing (the executor's live guards).
    Returns the occupying tasks and those groups."""
    seen = {t.upid for t in tasks if t.upid}
    written = {(t.ds, t.ns, t.group) for t in tasks if t.kind == "backup" and t.group}
    # PBS names no namespace in a writer's id: one without is this backup's only if it started with it or later
    unnamed: dict[tuple, list[datetime]] = {}
    for t in tasks:
        if t.kind == "backup" and t.group and not t.ns:
            unnamed.setdefault((t.ds, t.group), []).append(t.started)
    open_ids = {row["id"] for row in own_rows if row["ended_at"] is None}
    for task_id in [i for i in _unsettled_since if i not in open_ids]:
        del _unsettled_since[task_id]
    out: list[Task] = []
    groups: set[GroupKey] = set()
    for row in own_rows:
        if row["ended_at"] is not None:
            continue
        if (row["upid"] or "") in seen:  # running (again): a read that left it out once was no end
            _unsettled_since.pop(row["id"], None)
            continue
        if row["kind"] not in ("verify", "gc", "backup"):
            continue
        if row["kind"] == "backup" and row.get("cluster_id") is None:
            continue
        if row["kind"] in ("verify", "gc") and row["pbs_host"] not in readable:
            # Its PBS was not read this tick: nothing is known of the task, and the five minutes do not start
            # (seen live, v4.33.0: one such tick in the middle of a GC, and nothing held the slot at its end).
            continue
        fresh = now - _unsettled_since.setdefault(row["id"], now) <= UNSETTLED_HOLD
        ds = (row["pbs_host"], row["store"])
        if row["kind"] in ("verify", "gc"):
            if fresh:
                out.append(
                    Task(
                        kind=row["kind"],
                        ds=ds,
                        ns=row["ns"] or "",
                        group=(row["grp"] or "") if row["kind"] == "verify" else "",
                        node="",
                        src=None,
                        started=row["started_at"],
                        ours=False,
                    )
                )
            continue
        ns, grp = row["ns"] or "", row["grp"] or ""
        groups.add((*ds, ns, grp))
        if (ds, ns, grp) in written or any(
            at >= row["started_at"] - _SNAP_TASK_SLACK for at in unnamed.get((ds, grp), ())
        ):  # PBS still lists its writer (its id names no namespace): counted already
            continue
        if fresh and (row["cluster_id"], row["node"] or "") in read_nodes:
            out.append(
                Task(
                    kind="backup",
                    ds=ds,
                    ns=ns,
                    group=grp,
                    node=row["node"] or "",
                    src=None,
                    started=row["started_at"],
                    ours=False,
                    cluster_id=row["cluster_id"],
                )
            )
    return out, frozenset(groups)


def _own_start(row: Mapping[str, Any]) -> datetime:
    """When an own task started, as PBS counts it (its UPID's start, whole seconds)."""
    return _upid_started(row["upid"]) or row["started"].replace(microsecond=0)


def _stored_verifies(stored: _Stored, hosts: Mapping[int, str], keys: set[GroupKey]) -> dict[GroupKey, datetime]:
    """Group -> start of the newest verify task the stored listing names for one of its snapshots."""
    newest: dict[GroupKey, datetime] = {}
    for row in stored.snapshot_rows:
        if not row.get("verify_upid"):
            continue
        key = (hosts.get(row["pbs_id"]), row["store"], row["ns"], f"{row['backup_type']}/{row['backup_id']}")
        started = _upid_started(row["verify_upid"])
        if key in keys and started is not None and (key not in newest or started > newest[key]):
            newest[key] = started
    return newest


def _group_key(row: Mapping[str, Any]) -> GroupKey:
    return (row["host"], row["store"], row["ns"], row["group"])


def _read_own_verifies(
    own: list[dict[str, Any]],
    stored: _Stored,
    hosts: Mapping[int, str],
    askable: set[DsKey],
    by_host: Mapping[str, list[Mapping[str, Any]]],
    now: datetime,
    mismatch: Callable[[Mapping[str, Any], list[dict[str, Any]]], bool] | None = None,
) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """(own verify, its group's snapshots as PBS listed them after it ended) for
    every finished own verify whose effect the stored listing cannot show yet
    (no snapshot of the group names a verify started at or after it). Each is
    read from PBS once (memoised per task id). A read that fails in any way
    leaves the stored state standing and is tried again after RETRY_AFTER_S: a
    transport failure (timeout, connection) backs the whole PBS host off, so a
    hanging endpoint costs one timeout per host and back-off; any other failure
    (an HTTP error, an answer that cannot be read) backs off only that task, so
    it does not keep the host's other tasks unread. Each kind of failure is
    logged once per host at WARNING. Only datastores in `askable` (PBS readable,
    not in maintenance) are asked. A finished OK verify PBS shows no effect of
    is logged once, when it is read."""
    done = [r for r in own if r["kind"] == "verify" and r["ended"] is not None and r["group"] and r["upid"]]
    shown = _stored_verifies(stored, hosts, {_group_key(r) for r in done})
    pending = [r for r in done if shown.get(_group_key(r), _NEVER) < _own_start(r)]
    ids = {r["id"] for r in pending}
    with _state_lock:
        for task_id in [i for i in _fresh if i not in ids]:
            del _fresh[task_id]
        live = {("host", r["host"]) for r in pending} | {("task", i) for i in ids}
        for retry_key in [k for k in _fresh_retry if k not in live]:
            del _fresh_retry[retry_key]
        answers = {i: _fresh[i] for i in ids if i in _fresh}
        due = [r for r in pending if r["id"] not in answers and (r["host"], r["store"]) in askable]

    def waiting(retry_key: tuple) -> bool:
        return _time.monotonic() < _fresh_retry.get(retry_key, 0.0)

    for r in sorted(due, key=lambda r: r["id"]):
        with _state_lock:
            if waiting(("host", r["host"])) or waiting(("task", r["id"])):
                continue
        rows = None
        errors: list[BaseException] = []
        for conn in by_host.get(r["host"], []):
            try:
                rows = fetch_group_snapshots(dict(conn), r["store"], r["ns"], r["group"])
                break
            except Exception as exc:  # whatever fails here, the stored state stands and the tick goes on
                errors.append(exc)
                _warn_unreadable(r["host"], exc, f"snapshots of {'/'.join(p for p in _group_key(r) if p)}")
        with _state_lock:
            if rows is None:
                transport = bool(errors) and all(_transport_error(e) for e in errors)
                retry_key = ("host", r["host"]) if transport else ("task", r["id"])
                _fresh_retry[retry_key] = _time.monotonic() + RETRY_AFTER_S
                continue
            _fresh_retry.pop(("host", r["host"]), None)
            _fresh_retry.pop(("task", r["id"]), None)
            _fresh[r["id"]] = rows
        answers[r["id"]] = rows
        if (mismatch or (lambda v, rs: _no_effect(v, rs, now)))(r, rows):
            logger.warning("conductor: verify provenance mismatch %s", "/".join(p for p in _group_key(r) if p))
    return [(r, answers[r["id"]]) for r in sorted(pending, key=lambda r: r["ended"]) if r["id"] in answers]


_GATEWAY_ERRORS = (502, 503, 504)


def _transport_error(exc: BaseException) -> bool:
    """A timeout or a failed connection (anywhere in the cause chain), not an HTTP answer or a parse error."""
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, urllib.error.HTTPError):  # an answer; a gateway's "no PBS behind me" is transport
            return seen.code in _GATEWAY_ERRORS
        if isinstance(seen, OSError):  # URLError, TimeoutError, ConnectionError, socket errors
            return True
        seen = seen.__cause__ or seen.__context__
    return False


def _warn_unreadable(host: str, exc: BaseException, what: str) -> None:
    """WARNING once per (host, error type); later ones at debug."""
    with _state_lock:
        first = (host, type(exc).__name__) not in _warned
        _warned.add((host, type(exc).__name__))
    level = logging.WARNING if first else logging.DEBUG
    logger.log(level, "Conductor: %s unreadable on PBS %s (%s: %s); the stored state stands", what, host,
               type(exc).__name__, exc)  # fmt: skip


def _expected(verify: Mapping[str, Any], rows: list[dict[str, Any]], recheck_days: int, pull_target: bool) -> bool:
    """Whether PBS had to verify at least one snapshot it lists for this own verify - by PBS's own skip
    rule, on the state as it was when the task started (`_own_start`):
    in scope is every snapshot of the group that existed then (one named snapshot: only that one); the
    filter was off (`planner._verify_action`) for a named snapshot, on a namespace a sync writes into and
    when a failed snapshot was due again (VERIFY_FAILED_RETRY_DAYS): then every snapshot in scope was due.
    With the filter on (`ignore-verified` + `outdated-after`), PBS skips a snapshot that carries any
    verification (ok or failed) whose task started no more than `recheck_days` whole days before; a
    verification whose start cannot be read is taken as skipped (no alarm on a guess)."""
    start = _own_start(verify)
    named = verify.get("snapshot_time")

    def at(row: Mapping[str, Any]) -> datetime:
        return datetime.fromtimestamp(int(row["backup_time"]), UTC)

    def failed_long_ago(row: Mapping[str, Any]) -> bool:
        last = _upid_started(row["verify_upid"])
        return last is not None and start - last >= timedelta(days=planner.VERIFY_FAILED_RETRY_DAYS)

    scope = [r for r in rows if at(r) <= start and (named is None or at(r) == named)]
    retry_due = any(r["verify_state"] == "failed" and failed_long_ago(r) for r in scope)
    if named is not None or pull_target or retry_due:
        return bool(scope)
    for r in scope:
        if not r["verify_state"]:
            return True
        last = _upid_started(r["verify_upid"])
        if last is not None and (start - last) // timedelta(days=1) > recheck_days:
            return True
    return False


def _no_effect(
    verify: Mapping[str, Any],
    rows: list[dict[str, Any]],
    now: datetime,
    recheck_days: int = chain.VERIFY_RECHECK_DAYS,
    pull_target: bool = False,
) -> bool:
    """An own verify that ended OK (within MISMATCH_HOLD), had at least one snapshot PBS was to verify
    (`_expected`), yet no snapshot PBS lists names it. A verify PBS rightly skipped entirely ("recently
    verified": nothing was due by PBS's rule) is no mismatch: no hold, no alarm."""
    return (
        bool(verify["ok"])
        and bool(rows)
        and now < verify["ended"] + MISMATCH_HOLD
        and not any(row["verify_upid"] == verify["upid"] for row in rows)
        and _expected(verify, rows, recheck_days, pull_target)
    )


@dataclass
class _Overlay:
    snaps: dict[GroupKey, tuple[Snap, ...]]
    verify_failed: dict[GroupKey, dict[datetime, datetime]]
    holds: dict[GroupKey, datetime]  # group -> no verify before (provenance mismatch)
    corrupt: set[tuple[GroupKey, datetime]] = field(default_factory=set)  # failed by an own verify
    quiet: dict[GroupKey, datetime] = field(default_factory=dict)  # group -> no verify before (silent, QUIET_HOLD)


def _apply_own_verifies(
    snaps: Mapping[GroupKey, tuple[Snap, ...]],
    failed: Mapping[GroupKey, Mapping[datetime, datetime]],
    answers: list[tuple[dict[str, Any], list[dict[str, Any]]]],
    own: list[dict[str, Any]],
    ctx: _SnapContext,
    now: datetime,
    mismatch: Callable[[Mapping[str, Any], list[dict[str, Any]]], bool] | None = None,
) -> _Overlay:
    """PBS's fresh answer replaces the stored verify state of the group's
    snapshots (the newest answer per group wins), with the provenance rule of
    `verified_here`: verified here only by a task that ran on this PBS (an own
    one counts from its end). A failure is cleared only when PBS reports the
    snapshot verified here; a snapshot the answer does not list keeps its
    stored state. An own OK verify PBS shows no effect of holds the group's
    verifies back until MISMATCH_HOLD after its end (stateless, with an alarm);
    one PBS skipped entirely (nothing was due by its rule) QUIET_HOLD, silently."""
    own_end = {(r["host"], r["upid"]): r["ended"] for r in own if r["upid"] and r["ended"] is not None}
    out = dict(snaps)
    out_failed = {k: dict(v) for k, v in failed.items()}
    holds: dict[GroupKey, datetime] = {}
    quiet: dict[GroupKey, datetime] = {}
    quiet_from: dict[GroupKey, datetime] = {}  # group -> the start of the verify that put it on a silent hold
    corrupt: set[tuple[GroupKey, datetime]] = set()
    newest: dict[GroupKey, list[dict[str, Any]]] = {}
    for verify, rows in answers:  # oldest end first: the newest answer wins
        key = _group_key(verify)
        newest[key] = rows
        if (mismatch or (lambda v, rs: _no_effect(v, rs, now)))(verify, rows):
            holds[key] = max(holds.get(key, _NEVER), verify["ended"] + MISMATCH_HOLD)
        elif (
            verify["ok"]
            and rows
            and now < verify["ended"] + QUIET_HOLD
            and not any(row["verify_upid"] == verify["upid"] for row in rows)
            # a snapshot that arrived after its start and has no verification is due for PBS too: the next
            # verify does real work, no hold
            and not any(
                not row["verify_upid"] and datetime.fromtimestamp(row["backup_time"], UTC) >= _own_start(verify)
                for row in rows
            )
        ):
            quiet[key] = max(quiet.get(key, _NEVER), verify["ended"] + QUIET_HOLD)
            quiet_from[key] = max(quiet_from.get(key, _NEVER), _own_start(verify))
    # L7: the answer is read once and kept; a finished snapshot the listing shows since that verify started and
    # that carries no verification is due for PBS too - the silent hold ends at once
    for key in [k for k in quiet if any(s.ended is not None and s.verified is None and s.time >= quiet_from[k]
                                         for s in snaps.get(k, ()))]:  # fmt: skip
        del quiet[key]
    for key, rows in newest.items():
        if key not in out:
            continue
        by_time = {datetime.fromtimestamp(row["backup_time"], UTC): row for row in rows}
        own_node = ctx.own_nodes.get(key[0])
        sources = ctx.pulled_from.get(key[:3])
        ambiguous = sources is not None and own_node is not None and own_node in {ctx.own_nodes.get(h) for h in sources}
        fails = out_failed.setdefault(key, {})
        changed = []
        for snap in out[key]:
            row = by_time.get(snap.time)
            if row is None or snap.ended is None:
                changed.append(snap)
                continue
            state, upid = row["verify_state"], row["verify_upid"]
            mine = own_end.get((key[0], upid or ""))
            verified = None
            if state == "failed":
                fails[snap.time] = mine or _upid_started(upid) or snap.time
                if mine is not None:
                    corrupt.add((key, snap.time))
            elif state == "ok" and mine is not None:
                verified = mine
            elif state == "ok" and ambiguous:
                verified = snap.verified  # the same node name on both ends: the stored judgement stands
            elif verified_here(state, upid, own_node, sources is not None):
                # the LATER of the stored judgement and this verification's start (a newer foreign verify PBS
                # reports; an unparsable UPID keeps the stored one) - else a no-op verify every other tick
                found = [v for v in (snap.verified, _upid_started(upid)) if v is not None]
                verified = max(found) if found else snap.time
            if verified is not None:
                fails.pop(snap.time, None)
            changed.append(replace(snap, verified=verified))
        out[key] = tuple(changed)
        if not fails:
            del out_failed[key]
    return _Overlay(out, out_failed, holds, corrupt, quiet)


_PROTECTION_KINDS = ("protect", "unprotect")


def _apply_own_protections(
    snaps: Mapping[GroupKey, tuple[Snap, ...]],
    own: list[dict[str, Any]],
    listed_at: Mapping[str, datetime],
) -> dict[GroupKey, tuple[Snap, ...]]:
    """An own protect/unprotect the stored listing cannot show yet (it ended at or after the PBS's last
    listing, `listed_at` per host): a successful one is laid over the listed flag (protected / not), one that
    failed or whose outcome is unknown makes the flag unknown - nothing is decided on that snapshot until the
    next listing shows the truth (an unknown one is retried only if that listing still shows it unchanged).
    The latest own task per snapshot wins. Limit: a listing read before the task but stored after it ends the
    overlay early; the worst case is one more, harmless PUT."""
    latest: dict[tuple[GroupKey, datetime], Mapping[str, Any]] = {}
    for row in sorted(own, key=lambda r: r["id"]):
        if row["kind"] not in _PROTECTION_KINDS or row["ended"] is None or row.get("snapshot_time") is None:
            continue
        if row["ended"] < listed_at.get(row["host"], _NEVER):
            continue  # the listing is newer: it decides
        latest[(_group_key(row), row["snapshot_time"])] = row
    if not latest:
        return dict(snaps)
    out = {}
    for key, group in snaps.items():
        changed = []
        for snap in group:
            row = latest.get((key, snap.time))
            if row is not None:
                flag = (row["kind"] == "protect") if row["ok"] is True else None
                snap = replace(snap, protected=flag)
            changed.append(snap)
        out[key] = tuple(changed)
    return out


def _own_protected() -> tuple[dict[tuple[GroupKey, datetime], Place], frozenset[tuple[GroupKey, datetime]]]:
    """(State.own_protected, State.own_unknown) from every own protect/unprotect not refused: per snapshot
    the latest successful one, if a protect, with the source namespace it recorded; and the snapshots whose
    latest own task is a protect of unknown outcome after no successful protect."""
    success: dict[tuple[GroupKey, datetime], Mapping[str, Any]] = {}
    latest: dict[tuple[GroupKey, datetime], Mapping[str, Any]] = {}
    for r in db.list_own_protections():  # oldest first
        key = ((r["pbs_host"], r["store"], r["ns"] or "", r["grp"] or ""), r["snapshot_time"])
        latest[key] = r
        if r["ok"] is True:
            success[key] = r
    own = {k: (r["src_host"], r["src_store"], r["src_ns"]) for k, r in success.items() if r["kind"] == "protect"}
    unknown = frozenset(k for k, r in latest.items() if r["kind"] == "protect" and r["ok"] is None and k not in own)
    return own, unknown


def _copies(found: _RetentionGuests) -> tuple[Copy, ...]:
    """State.copies: every guest's group with an offsite copy, of every registered cluster (from the
    database, whatever the cluster's switch), minus the datastores a cluster blocks; nothing when blind
    (fail closed: no mapping, no protection duty)."""
    if found.blind:
        return ()
    return tuple(
        Copy(g.cluster_id, g.vmid, g.target, g.offsite)
        for g in found.guests
        if g.target is not None
        and g.offsite is not None
        and g.target[:2] not in found.blocked
        and g.offsite[:2] not in found.blocked
    )


_ambiguous_logged: dict[GroupKey, date] = {}


def _log_ambiguous(state: State) -> None:
    """An offsite group fed from different source groups: logged once per group and day."""
    today = state.now.date()
    for key in planner.ambiguous_offsite(state):
        if _ambiguous_logged.get(key) != today:
            _ambiguous_logged[key] = today
            logger.warning("Conductor: offsite group %s is fed from more than one source group; its protection"
                           " is not managed", "/".join(p for p in key if p))  # fmt: skip


def _switches(now: datetime) -> tuple[datetime | None, bool, dict[str, datetime]]:
    """(global pause until, global stop, PBS host -> maintenance until) from the
    operator's switches; one whose limit has passed is not set, one without a limit holds."""
    pause, stopped, maintenance = None, False, {}
    for row in db.list_switches():
        until = row["until"]
        if until is not None and until <= now:
            continue
        if row["scope"] == "global" and row["state"] == "stop":
            stopped = True
        elif row["scope"] == "global" and row["state"] == "pause":
            pause = until or _FOREVER
        elif row["scope"] == "pbs" and row["state"] == "maintenance" and row["key"]:
            maintenance[row["key"]] = until or _FOREVER
    return pause, stopped, maintenance


# --- stage 3: own backups and cluster switches ---

# A cluster in `active`: its nodes' finished vzdump runs of the last RECENT_SPAN, read every RECENT_EVERY seconds.
RECENT_EVERY = 300.0
RECENT_SPAN = timedelta(hours=3)
# After a run of one of Backup Sentinel's emergency jobs ended on a node: nothing new starts there for this long (its
# guests' snapshots appear only after the next listing).
EMERGENCY_SETTLE = timedelta(minutes=70)
# An own backup that ended OK counts as the group's backup until the listing shows a snapshot this close to it.
OWN_BACKUP_SLACK = timedelta(minutes=2)
# Meanwhile no verify of the group (the laid-over snapshot is not on the PBS's listing yet).
OWN_BACKUP_VERIFY_HOLD = timedelta(hours=1)
# Ends of an own backup that are not a failed attempt: the node was busy, PVE started nothing, a manual run.
NOT_AN_ATTEMPT = ("node_busy", "not_started", "manual")
# A failed own backup is not tried again before this long after its end.
RETRY_GAP = timedelta(minutes=30)
# A request that ended OK: this long its snapshot may stay unidentified (the log unreadable) and not pruned.
REQUEST_SNAPSHOT_WAIT = timedelta(hours=1)


def failed_attempt(row: Mapping[str, Any]) -> bool:
    """Whether an ended own backup is a failed attempt of its guest's night (or slot): it failed, the node was
    not merely busy, PVE started it - and, when it ran for a request (`request_id`, provenance), only when the
    guest was due anyway at its start (`request_due`)."""
    if row["ok"] is not False or row["ended_at"] is None or str(row["detail"] or "").startswith(NOT_AN_ATTEMPT):
        return False
    return row.get("request_id") is None or bool(row.get("request_due"))


REQUEST_PRUNE_HOLD = timedelta(hours=24)  # a protect not yet set keeps its group from pruning at most this long


def backup_requests(now: datetime) -> tuple[tuple[BackupRequest, ...], dict, frozenset[GroupKey]]:
    """(State.backup_requests, State.request_protect, State.request_pending_groups) from the database; nothing
    on an error (no requested backup starts, no protection is touched)."""
    try:
        open_rows = db.open_backup_requests()
        protections = db.request_protections()
        pending = db.request_snapshots_pending(now - REQUEST_SNAPSHOT_WAIT)
    except Exception as exc:
        _once.failed("backup_requests", "reading the backups on request", exc)
        return (), {}, frozenset()
    _once.ok("backup_requests", "reading the backups on request")
    requests = tuple(
        BackupRequest(
            r["id"], r["cluster_id"], r["vmid"], r["run"], r["requested_at"], r["not_before"], r["expires_at"]
        )
        for r in open_rows
    )
    protect = {
        ((r["pbs_host"], r["store"], r["ns"] or "", r["grp"]), r["snapshot_time"]): RequestProtection(
            r["id"],
            r["protect_until"],
            r["protected_at"] is not None,
            r["release_asked_at"] is not None,
            (r["ended_at"] + REQUEST_PRUNE_HOLD) if r["ended_at"] is not None else None,
        )
        for r in protections
    }
    groups = frozenset((r["pbs_host"], r["store"], r["ns"] or "", r["grp"]) for r in pending)
    return requests, protect, groups


# A stored failed backup without a UPID is the same as an own one that started this close to it.
_SAME_FAILURE = timedelta(minutes=5)
_recent: dict[tuple[int, str], tuple[float, list[dict[str, Any]]]] = {}


def cluster_switches(now: datetime) -> tuple[dict[int, tuple[datetime | None, bool]], dict[tuple[int, str], datetime]]:
    """(cluster id -> (pause until, stopped), (cluster id, node) -> maintenance until) from the switches of scope
    `cluster` and `node` that hold at `now` (one without a limit holds until "continue")."""
    clusters: dict[int, tuple[datetime | None, bool]] = {}
    nodes: dict[tuple[int, str], datetime] = {}
    for row in db.cluster_switch_rows(now):
        until = row["until"] or _FOREVER
        if row["scope"] == "cluster" and str(row["key"]).isdigit():
            pause, stopped = clusters.get(int(row["key"]), (None, False))
            if row["state"] == "stop":
                stopped = True
            elif row["state"] == "pause":
                pause = until
            clusters[int(row["key"])] = (pause, stopped)
        elif row["scope"] == "node" and row["state"] == "maintenance":
            cid, sep, node = str(row["key"]).partition("/")
            if sep and cid.isdigit() and node:
                nodes[(int(cid), node)] = until
    return clusters, nodes


def maintenance_spans(now: datetime, cluster_id: int | None = None) -> dict[int, tuple[maintenance.Span, ...]]:
    """cluster id -> its maintenance windows from `maintenance.HORIZON_BACK` before to `HORIZON_AHEAD` after `now`
    (`maintenance.merged`: overlapping ones as one), in the app's time zone. Read from the database every call."""
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    since, until = now - maintenance.HORIZON_BACK, now + maintenance.HORIZON_AHEAD
    by_cluster: dict[int, list[maintenance.Window]] = {}
    for row in db.list_maintenance(cluster_id):
        by_cluster.setdefault(int(row["cluster_id"]), []).append(maintenance.Window.of(row))
    return {
        cid: tuple(maintenance.merged(maintenance.all_occurrences(windows, since, until, tz)))
        for cid, windows in by_cluster.items()
    }


def maintenance_now(cluster_id: int, now: datetime) -> maintenance.Span | None:
    """The cluster's maintenance that holds at `now`, read fresh (the executors' check before a start)."""
    return maintenance.active(maintenance_spans(now, cluster_id).get(cluster_id, ()), now)


def _with_switches(
    part: _ClusterPart,
    clusters: Mapping[int, tuple[datetime | None, bool]],
    nodes: Mapping[tuple[int, str], datetime],
    windows: Mapping[int, tuple[maintenance.Span, ...]] | None = None,
) -> _ClusterPart:
    pause, stopped = clusters.get(part.cluster.id, (None, False))
    spans = (windows or {}).get(part.cluster.id, ())
    return replace(
        part,
        cluster=replace(part.cluster, pause_until=pause, stopped=stopped, maintenance=spans),
        nodes=[replace(n, maintenance_until=nodes.get((n.cluster_id, n.name))) for n in part.nodes],
    )


def _recent_runs(cluster: Mapping[str, Any], node: str, now: datetime) -> list[dict[str, Any]]:
    """The node's finished vzdump runs of the last RECENT_SPAN (cached RECENT_EVERY; unreadable: the last answer)."""
    key = (cluster["id"], node)
    hit = _recent.get(key)
    if hit is not None and _time.monotonic() - hit[0] < RECENT_EVERY:
        return hit[1]
    label = f"reading the finished backups of node {node} of cluster {cluster['name']}"
    try:
        rows = pve_tasks.node_tasks(cluster, node, running=False, since=now - RECENT_SPAN)
    except APIError as exc:
        _once.failed(("recent", key), label, exc)
        rows = hit[1] if hit is not None else []
    else:
        _once.ok(("recent", key), label)
    _recent[key] = (_time.monotonic(), rows)
    return rows


def _settle_after_emergency(part: _ClusterPart, row: Mapping[str, Any], now: datetime) -> _ClusterPart:
    """`Node.settle_until` of an `active` cluster's online nodes: the end of a finished scheduled run (id "",
    user root@pam, seen live) that `emergency_backup.is_emergency_run` attributes to an own emergency job, plus
    EMERGENCY_SETTLE. A foreign single-guest run is not laid over (its task names no storage)."""
    if part.cluster.mode != "active":
        return part
    from app.services.conductor import emergency_backup  # (it reaches the engine, which imports this module)

    nodes = []
    for n in part.nodes:
        until = None
        for run in _recent_runs(row, n.name, now) if n.online else ():
            if str(run.get("id") or "") or run.get("user") != "root@pam" or not run.get("endtime"):
                continue
            started = datetime.fromtimestamp(int(run.get("starttime") or 0), UTC)
            if emergency_backup.is_emergency_run(part.cluster.id, started):
                end = datetime.fromtimestamp(int(run["endtime"]), UTC) + EMERGENCY_SETTLE
                until = end if until is None else max(until, end)
        nodes.append(replace(n, settle_until=until if until is not None and until > now else None))
    return replace(part, nodes=nodes)


def _own_backup_key(row: Mapping[str, Any]) -> GroupKey:
    return (row["pbs_host"], row["store"], row["ns"] or "", row["grp"] or "")


def _overlay_own_backups(
    snaps: Mapping[GroupKey, tuple[Snap, ...]], rows: Iterable[Mapping[str, Any]]
) -> tuple[dict[GroupKey, tuple[Snap, ...]], set[GroupKey]]:
    """An own backup that ended OK whose target group's listing has no snapshot from its start on (2 minutes
    slack) is laid over the listing as a finished snapshot (the hourly sync lists it later): the guest is not
    backed up a second time in the gap. Returns the snapshots and the groups laid over."""
    out = dict(snaps)
    laid: set[GroupKey] = set()
    for row in sorted(rows, key=lambda r: r["started_at"]):
        if row["ok"] is not True or row["ended_at"] is None:
            continue
        key = _own_backup_key(row)
        listed = out.get(key, ())
        if any(s.time >= row["started_at"] - OWN_BACKUP_SLACK for s in listed):
            continue
        newest = max(listed, key=lambda s: s.time, default=None)
        snap = Snap(
            time=row["started_at"],
            ended=row["ended_at"],
            verified=None,
            encrypted=newest.encrypted if newest is not None else False,
            protected=None,
        )
        out[key] = tuple(sorted((*listed, snap), key=lambda s: s.time))
        laid.add(key)
    return out, laid


def _own_failures(
    rows: Iterable[Mapping[str, Any]],
    stored: Iterable[Mapping[str, Any]],
    day_starts: Mapping[int, datetime],
    ends: Mapping[int, datetime | None] | None = None,
) -> dict[tuple[int, int], int]:
    """Own backups of the current backup day that failed as an attempt (not node busy, not started, manual) and
    are not among the stored failures already (same UPID, or one without a UPID that started this close).
    With `ends`: only those started before the cluster's end (the night's, D1: a daytime hourly run's failure is
    no attempt of the night)."""
    upids = {r["upid"] for r in stored if r.get("upid")}
    times: dict[tuple[int, int], list[datetime]] = {}
    for r in stored:
        if not r.get("upid"):
            times.setdefault((r["cluster_id"], r["vmid"]), []).append(r["started_at"])
    out: dict[tuple[int, int], int] = {}
    for r in rows:
        if not failed_attempt(r):
            continue
        key = (r["cluster_id"], r["vmid"])
        start = day_starts.get(r["cluster_id"])
        if start is None or r["started_at"] < start or (r["upid"] and r["upid"] in upids):
            continue
        end = (ends or {}).get(r["cluster_id"])
        if end is not None and r["started_at"] >= end:
            continue
        if any(abs(t - r["started_at"]) <= _SAME_FAILURE for t in times.get(key, ())):
            continue
        out[key] = out.get(key, 0) + 1
    return out


def _last_verify_start(rows: Iterable[Mapping[str, Any]]) -> dict[DsKey, datetime]:
    """Datastore -> start of the latest verify there (group verify or verification job, whatever its outcome)."""
    out: dict[DsKey, datetime] = {}
    for row in rows:
        key = (row["host"], row["store"])
        if key not in out or row["started"] > out[key]:
            out[key] = row["started"]
    return out


def verify_aborted_for_backup(own_rows: Iterable[Mapping[str, Any]]) -> dict[DsKey, datetime]:
    """L6: datastore -> the latest end (else start) of an own verify aborted for a backup (`aborted: backup_due`)."""
    out: dict[DsKey, datetime] = {}
    for row in own_rows:
        if row["kind"] != "verify" or not str(row.get("detail") or "").startswith("aborted: backup_due"):
            continue
        at = row.get("ended_at") or row["started_at"]
        key = (row["pbs_host"], row["store"])
        out[key] = max(out.get(key, at), at)
    return out


def _failure_counts(
    stored: Iterable[Mapping[str, Any]],
    own: Iterable[Mapping[str, Any]],
    starts: Mapping[int, datetime],
    ends: Mapping[int, datetime | None],
    now: datetime,
) -> dict[tuple[int, int], int]:
    """(cluster, vmid) -> failed attempts started in [the cluster's start, its end) (no end: until now): the
    stored PVE failures and Backup Sentinel's own."""
    own = list(own)
    # a backup on request of a guest that was not due is no attempt of its night, also once PVE's task list
    # has stored its failure (provenance: the own row's `request_id` / `request_due`)
    not_counted = {r["upid"] for r in own if r.get("upid") and r["ended_at"] is not None and not failed_attempt(r)
                   and r.get("request_id") is not None}  # fmt: skip
    stored = [r for r in stored if not (r.get("upid") and r["upid"] in not_counted)]
    out: dict[tuple[int, int], int] = {}
    for row in stored:
        start, end = starts.get(row["cluster_id"]), ends.get(row["cluster_id"])
        if start is None or row["started_at"] < start or (end is not None and row["started_at"] >= end):
            continue
        out[(row["cluster_id"], row["vmid"])] = out.get((row["cluster_id"], row["vmid"]), 0) + 1
    for key, count in _own_failures(own, stored, starts, ends).items():
        out[key] = out.get(key, 0) + count
    return out


def _in_day(g: Guest, night_ends: Mapping[int, datetime | None], now: datetime) -> bool:
    """An hourly guest after its cluster's night ended: its attempts are its daytime runs'."""
    end = night_ends.get(g.cluster_id)
    return g.plan.cadence == "hourly" and end is not None and now >= end


def attention(state: State) -> list[tuple[int, int]]:
    """(cluster id, vmid) of every guest that needs attention (two failed attempts this backup day)."""
    return sorted((g.cluster_id, g.vmid) for g in state.guests if g.needs_attention)


def hourly_slot(plan: Any, settings: Mapping[str, Any], tz: ZoneInfo, now: datetime) -> datetime | None:
    """D1: an hourly guest's latest slot at or before `now` inside its cluster's daytime window (else None)."""
    if plan.cadence != "hourly":
        return None
    start = settings.get("hourly_start") or chain.HOURLY_START
    end = settings.get("hourly_end") or chain.HOURLY_END
    return cadence.hourly_slot(now, tz, plan.hourly_every or chain.HOURLY_EVERY, _hhmm(_text(start)), _hhmm(_text(end)))


def _text(value: Any) -> str:
    return value.strftime("%H:%M") if hasattr(value, "strftime") else str(value)


# --- end stage 3 ---


def observe(now: datetime) -> State:
    return observe_full(now).state


def observe_full(now: datetime) -> Observation:
    with quiet_reads():
        return _observe(now)


def _pull_sources(
    route_rows: list[Mapping[str, Any]], sync_jobs: list[Mapping[str, Any]], hosts: Mapping[int, str]
) -> dict[Place, set[str]]:
    """Target namespace of a route or pull sync job -> the PBS hosts it pulls
    from (a job whose remote is not registered adds no host)."""
    sources: dict[Place, set[str]] = {}
    for r in route_rows:
        sources.setdefault((r["dst_host"], r["dst_store"], r["dst_ns"] or ""), set()).add(r["src_host"])
    for job in sync_jobs:
        host = hosts.get(job["pbs_id"])
        if job.get("direction") != "pull" or not host:
            continue
        remote = hosts.get(job.get("remote_pbs_id")) if job.get("remote_name") else host
        sources.setdefault((host, job["store"], job["ns"] or ""), set()).update({remote} if remote else set())
    return sources


def pull_namespaces(
    targets: Iterable[Place], namespaces: Iterable[Place], backup_targets: Iterable[Place]
) -> set[Place]:
    """The namespaces a sync writes into — the one definition the provenance of
    a verification, the verify parameters and the retention use: every pull
    target (`proposal_store.pull_targets`: of a route or a pull sync job) and
    every namespace below one (a pull copies a namespace with its children,
    and a route lands a guest's group below its target namespace), except a
    namespace below one that a guest backs up into directly."""
    roots = set(targets)
    direct = set(backup_targets)
    below = {
        place
        for place in namespaces
        if place not in direct and any(place[:2] == r[:2] and _under(place[2], r[2]) for r in roots)
    }
    return roots | below


def _pulled_from(pulled: set[Place], sources: Mapping[Place, set[str]]) -> dict[Place, set[str]]:
    """Every namespace a sync writes into -> the hosts the pulls into it (or above it) come from."""
    return {
        place: {h for root, hs in sources.items() if root[:2] == place[:2] and _under(place[2], root[2]) for h in hs}
        for place in pulled
    }


def _with_failures(
    snaps: Mapping[GroupKey, tuple[Snap, ...]], failed: Mapping[GroupKey, Mapping[datetime, datetime]]
) -> dict[GroupKey, tuple[Snap, ...]]:
    """The snapshots with `verify_failed_at` from the failed verifications known here."""
    return {
        key: tuple(
            replace(s, verify_failed_at=failed[key][s.time]) if s.time in failed.get(key, {}) else s for s in group
        )
        for key, group in snaps.items()
    }


@dataclass(frozen=True)
class _RetentionGuest:
    """What the retention needs of one guest (of any cluster, whatever its mode)."""

    target: GroupKey | None
    offsite: GroupKey | None
    override: Mapping[str, int] | None
    cadence: str
    cluster_id: int = 0
    vmid: int = 0
    offsite_override: Mapping[str, int] | None = None  # the guest's own retention of its offsite copy


@dataclass
class _RetentionGuests:
    guests: list[_RetentionGuest]
    blocked: set[DsKey]  # datastores of a cluster whose guests could not be read: no retention there
    # (host, store, ns, group) of a known guest that cannot be placed (no usable target, backup "none"), in
    # every namespace its cluster can write into (its PBS storages and the routes' copies of them): its old
    # groups there keep what nobody can resolve: no retention. Another cluster's namespace is not touched.
    unplaced: set[GroupKey]
    blind: bool  # not even those datastores are known: no retention at all
    # each unplaced key -> (guest label, cluster name): who it is, for the readiness text
    unplaced_by: dict[GroupKey, tuple[str, str]] = field(default_factory=dict)


def _cluster_stores(cid: int, hosts: Mapping[int, str], route_rows: list[Mapping[str, Any]]) -> set[DsKey]:
    """The datastores a cluster's guests may back up to (its PBS storages) and that routes copy those into."""
    stores = {(proposal_store.target_host(t, hosts), t["datastore"]) for t in db.list_pve_pbs_targets(cid)}
    return stores | {(r["dst_host"], r["dst_store"]) for r in route_rows if (r["src_host"], r["src_store"]) in stores}


def _cluster_places(cid: int, hosts: Mapping[int, str], route_rows: list[Mapping[str, Any]]) -> set[Place]:
    """The namespaces a cluster's guests may back up into (its PBS storages) and where routes copy those
    (a namespace below a route's source lands below its target, as `_offsite` maps a group)."""
    places = {
        (proposal_store.target_host(t, hosts), t["datastore"], t.get("namespace") or "")
        for t in db.list_pve_pbs_targets(cid)
    }
    copies = set()
    for place in places:
        for route in route_rows:
            if (copy := _offsite((*place, ""), route)) is not None:
                copies.add(copy[:3])
    return places | copies


def _retention_guests(
    clusters: Mapping[int, Mapping[str, Any]],
    settings: Mapping[int, Mapping[str, Any]],
    hosts: Mapping[int, str],
    route_rows: list[Mapping[str, Any]],
) -> _RetentionGuests:
    """Every registered cluster's guests from the database (no API call), whatever
    the cluster's conductor mode and whether its PVE could be observed. A cluster
    whose guests cannot be read blocks the retention of the datastores it uses;
    when even those cannot be told, nothing gets a retention (fail closed)."""
    routes = {r["id"]: r for r in route_rows}
    found = _RetentionGuests([], set(), set(), blind=False)
    for cid in sorted(clusters):
        try:
            vm_rows = db.list_cluster_guests(cid)
            plans, targets = page.load_plans(cid, vm_rows, settings.get(cid) or db.get_conductor_cluster(cid))
            by_storage = {t["storage_id"]: t for t in targets}
            places: set[Place] | None = None
            for vm in sorted(vm_rows, key=lambda v: v["vmid"]):
                plan = plans[vm["vmid"]]
                target, offsite = _places(vm, plan, by_storage, hosts, routes)
                if target is None:  # its existing groups cannot be told apart from unknown ones: fail closed
                    places = _cluster_places(cid, hosts, route_rows) if places is None else places
                    label = f"{vm['name']} ({vm['vmid']})" if vm.get("name") else str(vm["vmid"])
                    for place in places:
                        key = (*place, _group(vm))
                        found.unplaced.add(key)
                        found.unplaced_by.setdefault(key, (label, str(clusters[cid].get("name") or cid)))
                    continue
                found.guests.append(
                    _RetentionGuest(
                        target,
                        offsite,
                        plan.retention_override,
                        plan.cadence,
                        cid,
                        vm["vmid"],
                        plan.retention_offsite_override,
                    )
                )
        except Exception as exc:
            _once.failed(("retention", cid), f"reading the guests of cluster {clusters[cid]['name']} for prune", exc)
            try:
                found.blocked |= _cluster_stores(cid, hosts, route_rows)
            except Exception as again:
                _once.failed(("retention_stores", cid), "reading the datastores of a cluster for prune", again)
                return _RetentionGuests([], set(), set(), blind=True)
            continue
        _once.ok(("retention", cid), f"reading the guests of cluster {clusters[cid]['name']} for prune")
    return found


def _valid_keep(keep: Any) -> dict[str, int] | None:
    """A retention to prune with: known keep-* options only, each a whole number >= 1, at least one."""
    if not isinstance(keep, Mapping) or not keep:
        return None
    if any(k not in KEEP_KEYS or isinstance(v, bool) or not isinstance(v, int) or v < 1 for k, v in keep.items()):
        return None
    return dict(keep)


def strictest(rules: list[dict[str, int]]) -> dict[str, int]:
    """One keep set for a group several guests claim (operator's decision: prune by all rules, the stricter
    value wins - nothing may stay that fills the datastore unseen): the smaller count per keep option, over
    the options every rule has (an option one rule lacks keeps nothing by that rule). Rules without a common
    option: the one with the smallest sum of counts, whole (the first of those)."""
    first = rules[0]
    if all(r == first for r in rules):
        return dict(first)
    common = [k for k in KEEP_KEYS if all(k in r for r in rules)]
    if common:
        return {k: min(r[k] for r in rules) for k in common}
    return dict(min(rules, key=lambda r: sum(r.values())))


def shared_groups(guests: Iterable[_RetentionGuest]) -> dict[GroupKey, list[_RetentionGuest]]:
    """The groups more than one guest claims (the same VMID in two clusters, in one namespace; as a backup
    target or as an offsite copy) -> those guests, in the order given."""
    claims: dict[GroupKey, list[_RetentionGuest]] = {}
    for g in guests:
        for key in {g.target, g.offsite} - {None}:
            claims.setdefault(key, []).append(g)
    return {key: found for key, found in claims.items() if len(found) > 1}


def _retention(
    keys: Iterable[GroupKey],
    guests: Iterable[_RetentionGuest],
    roots: set[Place],
    ns_rows: Mapping[Place, Mapping[str, Any]],
    pbs_rows: Mapping[str, Mapping[str, Any]],
    app: Mapping[str, Any],
    unplaced: Collection[GroupKey] = frozenset(),
) -> dict[GroupKey, dict[str, int]]:
    """Group -> its resolved retention (spec "Retention"), always through the
    settings chain; fail closed: a group whose retention is not certain gets none.

    Before the chain (task 9): a namespace set to "do not prune" gives none to every group in it, an
    offsite copy included (its OWN namespace's flag counts, not only the root's); a namespace below a pull
    root that is no root itself and no guest backs up into (`job_retention.follows`) is pruned by the root's
    offsite retention for EVERY group in it (offsite copies and unknown groups alike - what the takeover
    preview says: "Offsite-Kopien: folgt <root>"). A namespace without a retention row of its own is pruned by
    the defaults of the chain, on an active datastore as in a dry run (operator's decision: empty fields mean
    the default shown in grey, nothing else).

    - a guest's own group: its override, else its namespace's for its cadence
      (the offsite one when the namespace is exactly a pull root);
    - a guest's offsite copy: its own offsite retention (`offsite_override`), else the offsite retention
      of the route's target namespace (its nearest pull-root ancestor, the row the UI edits);
    - any other group: the offsite retention in a pull root, else its namespace's daily default.
    `roots` are exactly `proposal_store.pull_targets` (the UI's definition, not
    the widened provenance one). Several guests claiming one group with different
    retentions prune it by `strictest`; a claim that is no valid keep set, or a group in `unplaced`, gives
    none. A guest's override applies to its primary backup only; its offsite copy has its own."""
    claims: dict[GroupKey, list[dict[str, int] | None]] = {}

    def claim(key: GroupKey, keep: Any) -> None:
        claims.setdefault(key, []).append(_valid_keep(keep))

    direct = {g.target[:3] for g in guests if g.target is not None}

    def chain_for(place: Place, override: Any, cadence: str | None, pull: bool) -> Any:
        return chain.resolve_retention(
            override, cadence, ns_rows.get(place), pbs_rows.get(place[0]), app, pull_target=pull
        )

    def root_of(place: Place) -> Place | None:
        here = [r[2] for r in roots if r[:2] == place[:2]]
        ns = job_retention.follows(place[2], here, [d[2] for d in direct if d[:2] == place[:2]])
        return None if ns is None else (*place[:2], ns)

    def no_prune(place: Place) -> bool:
        return bool((ns_rows.get(place) or {}).get("no_prune"))

    for g in guests:
        if g.target is not None:
            claim(g.target, chain_for(g.target[:3], g.override, g.cadence, g.target[:3] in roots))
        if g.offsite is not None:
            if no_prune(g.offsite[:3]):
                claim(g.offsite, {})
                continue
            above = [r for r in roots if r[:2] == g.offsite[:2] and _under(g.offsite[2], r[2])]
            if not above:
                claims.setdefault(g.offsite, []).append(None)
                continue
            root = max(above, key=lambda r: len(r[2]))
            claim(g.offsite, chain_for(root, g.offsite_override, None, True))
    result: dict[GroupKey, dict[str, int]] = {}
    for key in keys:
        if key in unplaced:
            continue
        if key in claims:
            values = claims[key]
            if all(v is not None for v in values):
                result[key] = strictest(values)
            continue
        place, root = key[:3], root_of(key[:3])
        if no_prune(place):
            continue
        found = chain_for(root, None, None, True) if root else chain_for(place, None, "daily", place in roots)
        keep = _valid_keep(found)
        if keep is not None:
            result[key] = keep
    return result


def _observe(now: datetime) -> Observation:
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    clusters = {c["id"]: c for c in db.list_clusters()}
    settings = {s["cluster_id"]: s for s in db.list_conductor_clusters() if s["cluster_id"] in clusters}
    stored_ds = {(d["pbs_host"], d["store"]): d for d in db.list_conductor_datastores()}
    # The defaults above the cluster / datastore / route: read live every tick (one query each).
    app = app_defaults.load()
    pbs_rows = db.list_conductor_pbs()
    connections = db.list_pbs_connections()
    hosts = {c["id"]: job_view.pbs_host(c["api_url"]) for c in connections}
    route_rows = db.list_conductor_routes()
    routes = {r["id"]: r for r in route_rows}

    parts: list[_ClusterPart] = []
    for cid, s in sorted(settings.items()):
        if s["mode"] == "off":
            continue
        try:
            effective = {
                **s,
                **{
                    f: chain.resolve_cluster_value(f, s, app).value
                    for f in ("start_time", "night_end", "weekly_day", "hourly_start", "hourly_end")
                },
            }
            parts.append(_observe_cluster(clusters[cid], effective, tz, now, hosts, routes))
        except Exception as exc:
            _once.failed(("cluster", cid), f"observing cluster {clusters[cid]['name']}", exc)
            continue
        _once.ok(("cluster", cid), f"observing cluster {clusters[cid]['name']}")
    # stage 3: the clusters' and nodes' switches; the nodes an emergency backup run just ended on
    switched, maintained = cluster_switches(now)
    windows = maintenance_spans(now)  # the clusters' maintenance windows (a planned pause with a reason)
    parts = [
        _settle_after_emergency(_with_switches(p, switched, maintained, windows), clusters[p.cluster.id], now)
        for p in parts
    ]
    guests = [g for p in parts for g in p.guests]

    # Every registered cluster's guests from the database (retention and the offsite copies): once per tick.
    retention_guests = _retention_guests(clusters, settings, hosts, route_rows)
    copies = _copies(retention_guests)
    # The datastores that matter: Backup Sentinel's own duties and where guests back up and copy to, and the
    # source of every copy on a conducted offsite datastore (its protection follows that source).
    stores: set[DsKey] = {k for k, d in stored_ds.items() if d["mode"] != "off"}
    stores |= {(g.target[0], g.target[1]) for g in guests if g.target}
    stores |= {c.target[:2] for c in copies if stored_ds.get(c.offsite[:2], {}).get("mode", "off") != "off"}
    used_routes = [routes[g.route_id] for g in guests if g.route_id in routes]
    relevant: set[DsKey] = stores | {(g.offsite[0], g.offsite[1]) for g in guests if g.offsite}
    relevant |= {(r["src_host"], r["src_store"]) for r in used_routes} | {
        (r["dst_host"], r["dst_store"]) for r in used_routes
    }
    relevant.discard(("", ""))

    by_host: dict[str, list[Mapping[str, Any]]] = {}
    for conn in sorted(connections, key=lambda c: c["id"]):
        by_host.setdefault(hosts[conn["id"]], []).append(conn)
    readable: set[str] = set()
    pbs_tasks: list[Task] = []
    # A datastore whose PBS answers but which is in maintenance mode (or whose configuration
    # cannot be read) is unknown: nothing is started there.
    ds_down: dict[DsKey, str] = {}
    for host in sorted({k[0] for k in relevant}):
        try:
            running = _read_pbs(host, by_host.get(host, []))
        except Exception as exc:
            _once.failed(("pbs", host), f"reading PBS {host}", exc)
            continue
        _once.ok(("pbs", host), f"reading PBS {host}")
        if running is None:
            continue
        readable.add(host)
        pbs_tasks += [_pbs_task(t, host, route_rows) for t in running]
        modes = _read_maintenance(host, by_host.get(host, []))
        for key in (k for k in relevant if k[0] == host):
            if modes is None:
                ds_down[key] = "datastore configuration unreadable"
            elif key[1] in modes:
                ds_down[key] = f"maintenance mode {modes[key[1]]}"
    for key in sorted(relevant):
        _once.note(
            ("datastore_down", key),
            key in ds_down,
            f"datastore {key[0]}/{key[1]}: {ds_down.get(key, '')}; not observed, nothing starts there",
        )
    tasks = _merge_backups([t for p in parts for t in p.tasks], pbs_tasks, guests)
    # What Backup Sentinel started itself: read every tick (it changes between two syncs).
    own_rows = db.list_own_tasks(now - timedelta(days=HISTORY_DAYS))  # includes every one still open
    # --- restore tests (stage 5): a running restore test occupies its source datastore while it reads; a PBS
    # `reader` that is the source side of a pull is the pull, not a restore ---
    try:
        tasks = restore_gate.without_pull_readers(tasks, own_rows)
        tasks += restore_gate.running_tasks(tasks, connections)
    except Exception as exc:
        _once.failed("restore_runs", "reading the running restore tests", exc)
    else:
        _once.ok("restore_runs", "reading the running restore tests")
    # --- end restore tests ---
    own = [_own_row(t) for t in own_rows]
    # A task settled as lost (its starting connection is gone) is no longer ours: it looks foreign,
    # occupies its slot and is never aborted.
    mine = {t["upid"] for t in own_rows if t["upid"] and not lost_task(t)}
    tasks = [replace(t, ours=True) if t.upid and t.upid in mine else t for t in tasks]
    read_nodes = {(n.cluster_id, n.name) for p in parts for n in p.nodes if n.online}
    unsettled, open_backup_groups = _unsettled_own(own_rows, tasks, readable, read_nodes, now)
    tasks += unsettled

    relevant_hosts = {k[0] for k in relevant}
    observed = [c for c in connections if hosts[c["id"]] in relevant_hosts]
    store_hosts = {s[0] for s in stores}
    stored = _load_stored(
        now,
        stores,
        [c["id"] for c in observed],
        [c["id"] for c in observed if hosts[c["id"]] in store_hosts],
        hosts,
        [p.cluster.id for p in parts],
    )
    history = stored.history
    upids = {h: list(u) for h, u in history.upids.items()}
    for t in pbs_tasks:
        upids.setdefault(t.ds[0], []).append(t.upid)
    sync_jobs = db.list_pbs_sync_jobs()
    sources = _pull_sources(route_rows, sync_jobs, hosts)
    roots = proposal_store.pull_targets(route_rows, sync_jobs, hosts)
    pulled = pull_namespaces(
        roots,
        {(hosts.get(r["pbs_id"]), r["store"], r["ns"]) for r in stored.snapshot_rows}
        | {g.offsite[:3] for g in guests if g.offsite},
        {g.target[:3] for g in guests if g.target},
    )
    snap_ctx = _SnapContext(stores, hosts, observed, readable, tasks, _pulled_from(pulled, sources), pbs_nodes(upids))
    found = _snapshots(stored, snap_ctx)
    # What an own verify did: asked from PBS once after it ended (the stored listing shows it only later).
    askable = {k for k in stores if k[0] in readable and k not in ds_down}
    recheck = {
        key: int(chain.resolve_verify_recheck(stored_ds.get(key) or db.datastore_defaults(*key),
                                              pbs_rows.get(key[0]), app).value)
        for key in stores
    }  # fmt: skip

    def mismatch(verify: Mapping[str, Any], rows: list[dict[str, Any]]) -> bool:
        """`_no_effect` with the datastore's re-check age and filter (the planner's `_verify_action`)."""
        ds = (verify["host"], verify["store"])
        days = recheck.get(ds, chain.VERIFY_RECHECK_DAYS)
        return _no_effect(verify, rows, now, days, (*ds, verify["ns"]) in snap_ctx.pulled_from)

    answers = _read_own_verifies(own, stored, hosts, askable, by_host, now, mismatch)
    overlay = _apply_own_verifies(found.snaps, found.verify_failed, answers, own, snap_ctx, now, mismatch)
    # What an own protect/unprotect did: laid over the listing until the next listing shows it.
    listed_at: dict[str, datetime] = {}
    for conn in observed:
        if conn.get("last_sync_at") is not None:
            host = hosts[conn["id"]]
            listed_at[host] = max(listed_at.get(host, conn["last_sync_at"]), conn["last_sync_at"])
    snaps = _with_failures(_apply_own_protections(overlay.snaps, own, listed_at), overlay.verify_failed)
    own_backups = db.list_own_backups(now - timedelta(days=FAILURE_DAYS))  # stage 3
    snaps, laid_over = _overlay_own_backups(snaps, own_backups)

    estimates = {cid: _estimates(rows) for cid, rows in stored.durations.items()}
    day_starts = {p.cluster.id: p.cluster.day_start for p in parts}
    # stage 3 (D1): the night's failures (before night_end) make the attempts and the attention mark; after the
    # night ends only an hourly guest's daytime runs fail - their count is the attempts in the day, never a mark.
    night_ends = {p.cluster.id: p.cluster.night_end for p in parts}
    failures = _failure_counts(stored.failures, own_backups, day_starts, night_ends, now)
    daytime = _failure_counts(
        stored.failures, own_backups, {c: e for c, e in night_ends.items() if e is not None and e <= now}, {}, now
    )
    powers = {p.cluster.id: p.power for p in parts}
    guests = [
        replace(
            g,
            est_incremental_s=estimates.get(g.cluster_id, {}).get(g.vmid, (0, 0))[0],
            est_full_s=estimates.get(g.cluster_id, {}).get(g.vmid, (0, 0))[1],
            bitmap_intact=_bitmap_intact(g, snaps, powers.get(g.cluster_id)),
            attempts=min(
                daytime.get((g.cluster_id, g.vmid), 0)
                if _in_day(g, night_ends, now)
                else failures.get((g.cluster_id, g.vmid), 0),
                2,
            ),
            needs_attention=failures.get((g.cluster_id, g.vmid), 0) >= 2,
        )
        for g in guests
    ]

    merged = _with_own(history, own)
    gc_rows: dict[DsKey, list[Mapping[str, Any]]] = {}
    for row in merged["gc"]:
        gc_rows.setdefault((row["host"], row["store"]), []).append(row)
    gc_est = {k: _duration(r) for k, rows in gc_rows.items() if (r := _latest_ok(rows))}
    datastores = []
    for key in sorted(relevant):
        row = stored_ds.get(key) or db.datastore_defaults(*key)
        known = key[0] in readable and key not in ds_down
        last_gc = _latest_ok(gc_rows.get(key, ()))
        if last_gc is not None:
            last_gc_end = last_gc["ended"]
        else:  # the history (35 days) shows none: the PBS's own GC status may know an older one
            last_gc_end = _gc_status(stored, key, by_host.get(key[0], [])) if known else None
        datastores.append(
            Datastore(
                key=key,
                mode=row["mode"],
                slow=bool(row["slow"]),
                gc_interval_days=int(chain.resolve_gc_interval(row, pbs_rows.get(key[0]), app).value),
                verify_recheck_days=int(chain.resolve_verify_recheck(row, pbs_rows.get(key[0]), app).value),
                verify_every_days=int(chain.resolve_verify_every(row, pbs_rows.get(key[0]), app).value),
                verify_read_threads=row.get("verify_read_threads"),
                # Asked only of a PBS that answered this tick (kept an hour): an older one refuses the parameter.
                read_threads_known=known and pbs_release.takes_read_threads(key[0], by_host.get(key[0], [])),
                last_gc_end=last_gc_end,
                gc_requested_at=gc_request.open_request(row.get("gc_requested_at"), last_gc_end, now),
                known=known,
                pull_namespaces=frozenset(p[2] for p in pulled if p[:2] == key),
            )
        )

    last_prune, not_before, verify_est = _group_history(
        merged["prune"] + merged["verify"], snaps, enabled_prune_jobs(hosts)
    )
    # A verify by size: the group's newest open snapshot in full and a measured time for each further one, at the
    # datastore's pace (`estimates.open_bytes`); where
    # that is not known (no size listed yet, nothing open, no verify measured) the last verify's duration stays.
    verify_rate = by_size.verify_rates(own_rows, snaps)
    verify_bytes: dict[GroupKey, int] = {}
    for key, group_snaps in snaps.items():
        rate = by_size.verify_rate(verify_rate, (key[0], key[1]))
        size = by_size.open_bytes(group_snaps, rate)
        seconds = by_size.verify_seconds(size, rate)
        if size:  # known without a pace too: the first verify with a size is what the pace is learned from
            verify_bytes[key] = size
        if size and seconds:
            verify_est[key] = seconds
    for key, rows in gc_rows.items():
        if (until := backoff_until((r["started"], r["ended"], r["ok"]) for r in rows)) is not None:
            not_before[("gc", (*key, "", ""))] = until
    for key, until in (*overlay.holds.items(), *overlay.quiet.items()):  # (only `holds` alarm)
        not_before[("verify", key)] = max(not_before.get(("verify", key), until), until)
    last_sync, sync_failures = _sync_history(history, guests, job_sources(sync_jobs, hosts))
    for key, until in sync_failures.items():
        not_before[("sync", key)] = until
    # Verification not listed yet (after the upgrade, until the next sync):
    # every snapshot would look unverified and be verified virtually for days.
    not_ready = {(key[0], key[1]) for key in found.held}
    for ds in sorted(stores):
        _once.note(
            ("verify_not_ready", ds),
            ds in not_ready,
            f"datastore {ds[0]}/{ds[1]}: verify state of some groups not read yet (next sync); no verify for them",
        )
    for key in found.held:
        not_before[("verify", key)] = max(not_before.get(("verify", key), now), now + NOT_READY_HOLD)
    for row in own_backups:  # stage 3 A8: the retry of a failed own backup waits RETRY_GAP after its end
        if failed_attempt(row):
            key = ("backup", _own_backup_key(row))
            not_before[key] = max(not_before.get(key, row["ended_at"]), row["ended_at"] + RETRY_GAP)
    for key in laid_over:  # stage 3: an own backup the listing does not show yet
        not_before[("verify", key)] = max(not_before.get(("verify", key), now), now + OWN_BACKUP_VERIFY_HOLD)

    pause_until, stopped, pbs_maintenance = _switches(now)
    own_protected, own_unknown = _own_protected()
    requests, request_protect, request_pending = backup_requests(now)
    state = State(
        now=now,
        clusters=tuple(p.cluster for p in parts),
        nodes=tuple(n for p in parts for n in p.nodes),
        guests=tuple(guests),
        datastores=tuple(datastores),
        snaps=snaps,
        last_prune=last_prune,
        routes=tuple(_route(r, now, tz, app) for r in route_rows),
        tasks=tuple(tasks),
        # Every PBS the datastores or routes sit on has its limit resolved (the planner's own fallback
        # never applies): the PBS's, else the app's, else the built-in.
        pulls_per_direction={
            host: int(chain.resolve_pulls(pbs_rows.get(host), app).value)
            for host in {*pbs_rows, *hosts.values(), *(k[0] for k in relevant)}
        },
        pulls_per_link={
            host: int(chain.resolve_link_pulls(pbs_rows.get(host), app).value)
            for host in {*pbs_rows, *hosts.values(), *(k[0] for k in relevant)}
        },
        line_mbit={
            host: int(chain.resolve_line(pbs_rows.get(host), app).value)
            for host in {*pbs_rows, *hosts.values(), *(k[0] for k in relevant)}
        },
        verify_rate=verify_rate,
        verify_est_bytes=verify_bytes,
        verify_cut=verify_cut(merged["verify"]),
        # Accepted approximation: PBS records a pull per namespace (the sync
        # job's worker id names no group), so no duration per group exists.
        sync_est_s={},
        last_sync=last_sync,
        not_before=not_before,
        retention=_state_retention(snaps, retention_guests, hosts, route_rows, roots, pbs_rows, app),
        pbs_maintenance=pbs_maintenance,
        global_pause_until=pause_until,
        global_stopped=stopped,
        own_protected=own_protected,
        own_unknown=own_unknown,
        copies=copies,
        open_backup_groups=open_backup_groups,
        verify_aborted_for_backup=verify_aborted_for_backup(own_rows),
        restore_queue=_restore_queue(),  # stage 5: the queued restore tests the gate was asked about
        verify_est_s=verify_est,  # how long a verify of a group runs: a verify waits for a write inside it
        last_verify_start=_last_verify_start(merged["verify"]),
        backup_requests=requests,
        request_protect=request_protect,
        request_pending_groups=request_pending,
    )
    # --- stage 4: offsite --- Backup Sentinel's own pulls: their groups, last pulls, back-off and estimates
    state = offsite_observe.apply(
        state,
        own_rows,
        db.list_pull_slots(),
        frozenset(str(c.get("api_token_id") or "") for c in connections),
        now,
    )
    # --- end stage 4 ---
    # A verify that failed is not started again while its group has not changed (from the database: survives a
    # restart).
    state = replace(state, verify_unchanged=failed_verify_unchanged(own_rows, state.snaps))
    _log_ambiguous(state)
    global _not_ready, _observed, _unchanged
    _not_ready = frozenset(not_ready)
    _unchanged = state.verify_unchanged
    _observed = frozenset(p.cluster.id for p in parts)
    with _state_lock:
        _ds_down.clear()
        _ds_down.update(ds_down)
    return Observation(
        state,
        verify_est,
        gc_est,
        overlay.verify_failed,
        _not_ready,
        frozenset(overlay.holds),
        frozenset(overlay.corrupt),
    )


def _restore_queue() -> tuple[RestoreWant, ...]:
    """Stage 5: the restore tests waiting in the queue (restore_gate.waiting_wants); none on an error."""
    try:
        wants = restore_gate.waiting_wants()
    except Exception as exc:
        _once.failed("restore_queue", "reading the restore queue", exc)
        return ()
    _once.ok("restore_queue", "reading the restore queue")
    return wants


def _state_retention(
    snaps: Mapping[GroupKey, tuple[Snap, ...]],
    found: _RetentionGuests,
    hosts: Mapping[int, str],
    route_rows: list[Mapping[str, Any]],
    roots: set[Place],
    pbs_rows: Mapping[str, Mapping[str, Any]],
    app: Mapping[str, Any],
) -> dict[GroupKey, dict[str, int]]:
    """State.retention: every observed group and every guest's group, minus the
    datastores a cluster blocks (see `_retention_guests`, read once per tick); nothing when blind."""
    if found.blind:
        return {}
    keys = {*snaps, *(g.target for g in found.guests if g.target), *(g.offsite for g in found.guests if g.offsite)}
    keys = {k for k in keys if k[:2] not in found.blocked}
    ns_rows = {(n["pbs_host"], n["store"], n["ns"]): n for n in db.list_conductor_namespaces()}
    return _retention(keys, found.guests, roots, ns_rows, pbs_rows, app, found.unplaced)


def _route(r: Mapping[str, Any], now: datetime, tz: ZoneInfo, app: Mapping[str, Any]) -> Route:
    windows = chain.resolve_route_value("windows", r, app).value
    is_open, end = in_window(windows, now, tz)
    return Route(
        id=r["id"],
        src=(r["src_host"], r["src_store"], r["src_ns"] or ""),
        dst=(r["dst_host"], r["dst_store"], r["dst_ns"] or ""),
        window_open=is_open,
        window_end=end,
        cycle_start=cycle_start(now, tz, chain.resolve_route_value("cycle_start", r, app).value),
        longest_window_s=longest_window_s(windows),
        mode=r.get("mode") or "off",  # stage 4: the route's own switch
        next_open=None if is_open else next_window_start(windows, now, tz),
        open_spans=chain.open_spans(windows, now, tz),
    )


def enabled_prune_jobs(hosts: Mapping[int, str]) -> dict[DsKey, list[Mapping[str, Any] | None]]:
    """Datastore -> the configurations of its enabled prune jobs (a schedule, no `disable`), as the hourly
    job-config sync stored them (None for a job stored without its configuration); one PBS registered twice
    lists each job once."""
    found: dict[DsKey, dict[str, Mapping[str, Any] | None]] = {}
    for row in db.list_pbs_jobs("prune"):
        host = hosts.get(row["owner_id"])
        if not host or not row["enabled"] or not str(row["schedule"] or "").strip():
            continue
        # Without its stored configuration a job's namespaces are unknown: None (its runs are not attributed).
        found.setdefault((host, row["store"]), {})[row["job_id"]] = dict(row["raw"]) if row.get("raw") else None
    return {key: list(jobs.values()) for key, jobs in found.items()}


def prune_job_covers(job: Mapping[str, Any], ns: str) -> bool:
    """Whether a prune job prunes namespace `ns`: its `ns` (none = the root) and the namespaces below it down
    to `max-depth` levels (none = full depth, 7; 0 = that namespace only)."""
    base = str(job.get("ns") or "").strip("/")
    raw = job.get("max-depth")
    try:
        depth = 7 if raw in (None, "") else int(raw)
    except TypeError, ValueError:
        depth = 7
    if ns == base:
        return True
    if base and not ns.startswith(base + "/"):
        return False
    return len((ns[len(base) + 1 :] if base else ns).split("/")) <= depth


def verify_cut(rows: Iterable[Mapping[str, Any]]) -> frozenset[GroupKey]:
    """The groups whose latest ENDED verify (by its start) did not end OK - see `State.verify_cut`. A verify
    still running says nothing yet: while the next try of a cut group runs, the group stays cut (it is not
    covered before that try has ended OK - seen live 2026-12-22: "Verify 100 %" while the retry was reading).
    A group never verified is not in it."""
    latest: dict[GroupKey, Mapping[str, Any]] = {}
    for row in rows:
        if row["kind"] != "verify" or not row["group"] or row["ended"] is None:
            continue
        key = (row["host"], row["store"], row["ns"], row["group"])
        if key not in latest or row["started"] >= latest[key]["started"]:
            latest[key] = row
    return frozenset(k for k, row in latest.items() if row["ok"] is not True)


def _group_history(
    rows: list[Mapping[str, Any]],
    snaps: Mapping[GroupKey, tuple[Snap, ...]],
    prune_jobs: Mapping[DsKey, list[Mapping[str, Any] | None]] | None = None,
) -> tuple[dict[GroupKey, datetime], dict[tuple[str, GroupKey], datetime], dict[GroupKey, int]]:
    """From the prune and verify rows (the history with own tasks merged in):
    last_prune (start of the last successful prune: what is written during
    it is not covered), back-off after failed prunes and verifies, and the
    duration of each group's last successful verify.

    A prune JOB run (`prunejob`) names no group and no job: its worker id is the store only (seen live). It
    is attributed through the job configuration (A5): when the store has exactly ONE enabled prune job
    (`prune_jobs`, the stored configuration), the run marks as pruned the groups of the namespaces that job
    covers (`prune_job_covers`: its `ns` and `max-depth`); with none or several, or one whose configuration
    is not stored, it marks nothing.
    Accepted approximation: the configuration is the current one, not the one at the time of the run."""
    groups_of_store: dict[DsKey, list[GroupKey]] = {}
    for key in snaps:
        groups_of_store.setdefault((key[0], key[1]), []).append(key)
    prune_jobs = prune_jobs or {}
    last_prune: dict[GroupKey, datetime] = {}
    runs: dict[tuple[str, GroupKey], list[tuple[datetime, datetime | None, bool | None]]] = {}
    verify_est: dict[GroupKey, int] = {}
    for row in sorted(rows, key=lambda r: r["started"]):
        if row["group"]:
            keys = [(row["host"], row["store"], row["ns"], row["group"])]
        elif row["kind"] == "prune":  # a prune job run: attributed through the one enabled job's namespaces
            jobs = prune_jobs.get((row["host"], row["store"]), [])
            keys = (
                [k for k in groups_of_store.get((row["host"], row["store"]), []) if prune_job_covers(jobs[0], k[2])]
                if len(jobs) == 1 and jobs[0] is not None
                else []
            )
        else:  # a verification job: names no group
            keys = []
        for key in keys:
            if row["kind"] == "prune" and row["ok"]:
                last_prune[key] = max(last_prune.get(key, row["started"]), row["started"])
            if row["group"]:
                runs.setdefault((row["kind"], key), []).append((row["started"], row["ended"], row["ok"]))
            if row["kind"] == "verify" and row["ok"] and row["ended"] is not None and row["group"]:
                verify_est[key] = _duration(row)
    not_before = {k: until for k, seq in runs.items() if (until := backoff_until(seq)) is not None}
    return last_prune, not_before, verify_est


def job_sources(sync_jobs: Iterable[Mapping[str, Any]], hosts: Mapping[int, str]) -> dict[tuple[str, str], DsKey]:
    """(PBS host, id of a pull sync job on it) -> the datastore it pulls from. A job whose remote PBS is not
    registered has no entry (its source is unknown)."""
    out: dict[tuple[str, str], DsKey] = {}
    for job in sync_jobs:
        host = hosts.get(job["pbs_id"])
        if job.get("direction") != "pull" or not host or not job.get("remote_store"):
            continue
        remote = hosts.get(job.get("remote_pbs_id")) if job.get("remote_name") else host
        if remote:
            out[(host, job["job_id"])] = (remote, job["remote_store"])
    return out


def _sync_history(
    history: _History, guests: list[Guest], sources: Mapping[tuple[str, str], DsKey] | None = None
) -> tuple[dict[GroupKey, datetime], dict[GroupKey, datetime]]:
    """Per offsite group: the end of the last successful pull into its
    namespace and the back-off after failed ones.

    Accepted approximation: a pull job copies a whole namespace (its worker
    id names no group), so it counts for every offsite group in or below its
    namespace; a one-off pull names no namespace and counts for the datastore.
    A group filter on the job is not visible.

    Two routes may copy into ONE namespace from different datastores. A run of a job whose source is known
    (`sources`, by its job id) counts only for the groups whose guest backs up into that source: another
    route's run copied nothing of this group, so it neither marks it pulled this cycle nor backs it off. A run
    whose source is NOT known (a job that is gone, a row stored before job ids were) does not count in a
    namespace fed from several datastores: counting it could hide a missed copy for a whole cycle, not counting
    it costs at most one pull that finds something new (a group whose copy is current is never pulled)."""
    sources = sources or {}
    last: dict[GroupKey, datetime] = {}
    runs: dict[GroupKey, list[tuple[datetime, datetime | None, bool | None]]] = {}
    origins: dict[GroupKey, set[DsKey]] = {}
    for g in guests:
        if g.offsite and g.target:
            origins.setdefault(g.offsite, set()).add((g.target[0], g.target[1]))
    fed: dict[Place, set[DsKey]] = {}  # (host, store, a run's namespace) -> the datastores its groups come from

    def several_sources(host: str, store: str, ns: str) -> bool:
        place = (host, store, ns)
        if place not in fed:
            fed[place] = {
                o for k, found in origins.items() if (k[0], k[1]) == (host, store) and _under(k[2], ns) for o in found
            }
        return len(fed[place]) > 1

    for key in {g.offsite for g in guests if g.offsite}:
        for row in history.sync_by_store.get((key[0], key[1]), ()):
            if not _under(key[2], row["ns"]):
                continue
            # --- stage 4: offsite --- a run of an own pull slot job pulled ONE group: counted per group
            # through the own task (offsite_observe), never for the whole namespace
            if offsite_ids.is_own_pull_job(row.get("job_id") or ""):
                continue
            # --- end stage 4 ---
            source = sources.get((key[0], row.get("job_id") or ""))
            if source is not None and origins.get(key) and source not in origins[key]:
                continue  # another route's job into the same namespace
            if source is None and several_sources(key[0], key[1], row["ns"]):
                continue  # whose run it was is not known
            runs.setdefault(key, []).append((row["started"], row["ended"], row["ok"]))
            if row["ok"] and row["ended"] is not None:
                last[key] = max(last.get(key, row["ended"]), row["ended"])
    failures = {k: until for k, seq in runs.items() if (until := backoff_until(seq)) is not None}
    return last, failures
