"""The conductor's observer: the complete `State` the planner gets every cycle.

Everything comes from the database (what the hourly sync stored) except what
runs right now: one read of the running tasks per physical PBS, and per
cluster in a conductor mode its running vzdump tasks (the cached read the
cluster page shares) and its recent task list (guest starts and stops, for the
dirty bitmap). Only GET requests: nothing here changes anything on PVE or PBS.

Best effort, isolated: a server that cannot be read makes what it holds
unknown (a PBS's datastores `known=False`, a cluster's nodes offline) and is
left alone for a while; a state change is logged once, not every minute.
"""

from __future__ import annotations

import logging
import statistics
import threading
import time as _time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app import db
from app.config import DEFAULT_TIMEZONE
from app.services import job_view
from app.services.api_client import APIError, quiet_reads
from app.services.backup_location import connection_location
from app.services.conductor import page, proposal_store
from app.services.conductor.model import (
    Cluster,
    Datastore,
    DsKey,
    GroupKey,
    Guest,
    Node,
    Route,
    Snap,
    State,
    Task,
)
from app.services.conductor.settings import DEFAULT_WINDOWS, in_window
from app.services.pbs import fetch_running_tasks, may_list_all_tasks
from app.services.proxmox import PowerTasks, fetch_guest_power_tasks
from app.services.proxmox_progress import running_backup_progress_cached

logger = logging.getLogger(__name__)

__all__ = ["APIError", "Observation", "observe", "observe_full"]

# How far back the stored PBS task history is read (it is kept 35 days).
HISTORY_DAYS = 35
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
DEFAULT_CYCLE = [4, "18:00"]  # as conductor.page: Friday evening


@dataclass(frozen=True)
class Observation:
    """The planner's state plus what the dry run needs to estimate ends."""

    state: State
    verify_est_s: Mapping[GroupKey, int] = field(default_factory=dict)  # last successful verify of the group
    gc_est_s: Mapping[DsKey, int] = field(default_factory=dict)  # last successful GC of the datastore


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


def reset() -> None:
    """Forget back-offs and cached rights (tests)."""
    _health.reset()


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
            tasks = fetch_running_tasks(dict(conn))
        except APIError as exc:
            reasons.append(f"{conn['name']}: {exc}")
            continue
        _health.up(key, f"PBS {host}")
        return tasks
    _health.down(key, f"PBS {host}", "; ".join(reasons) or "no registration")
    return None


@dataclass
class _ClusterRead:
    vzdump: dict[int, dict[str, Any]] | None  # vmid -> running backup; None: not readable
    power: PowerTasks | None  # None: not readable


def _read_cluster(cluster: Mapping[str, Any], node_names: list[str]) -> _ClusterRead:
    key = ("pve", cluster["id"])
    label = f"cluster {cluster['name']}"
    if not (cluster.get("api_user") and cluster.get("token_id") and cluster.get("token_secret")):
        _health.down(key, label, "not registered")
        return _ClusterRead(None, None)
    if _health.waiting(key):
        return _ClusterRead(None, None)
    progress, complete = running_backup_progress_cached(dict(cluster), node_names)
    if not complete:
        _health.down(key, label, "running backups not readable on every node")
        return _ClusterRead(None, None)
    try:
        power = fetch_guest_power_tasks(dict(cluster))
    except APIError as exc:
        logger.debug("Guest start/stop tasks of %s unreadable: %s", cluster["name"], exc)
        power = None
    _health.up(key, label)
    return _ClusterRead(progress, power)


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


@dataclass
class _History:
    """The stored PBS task history, one row per task even when a PBS is registered twice."""

    rows: list[dict[str, Any]]

    def of(self, kind: str) -> list[dict[str, Any]]:
        return [r for r in self.rows if r["kind"] == kind]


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
    except (ValueError, OSError):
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


def _snapshots(
    stores: set[DsKey],
    conns: list[Mapping[str, Any]],
    hosts: Mapping[int, str],
    history: _History,
    pull_stores: set[DsKey],
    own_nodes: Mapping[str, str],
    running: list[Task],
) -> dict[GroupKey, tuple[Snap, ...]]:
    """Every snapshot on the given datastores (any guest, known or not), with
    end, verification (where it happened) and encryption as far as the stored
    data tells. A snapshot still being written has neither end nor
    verification; a running backup seen live without a stored snapshot yet
    gets one at its start."""
    store_hosts = {s[0] for s in stores}
    pbs_ids = [c["id"] for c in conns if hosts.get(c["id"]) in store_hosts]
    rows: dict[GroupKey, dict[datetime, Mapping[str, Any]]] = {}
    for row in db.list_pbs_snapshots(pbs_ids):
        host = hosts.get(row["pbs_id"])
        if (host, row["store"]) not in stores:
            continue
        key = (host, row["store"], row["ns"], f"{row['backup_type']}/{row['backup_id']}")
        at = datetime.fromtimestamp(int(row["backup_time"]), UTC)
        seen = rows.setdefault(key, {})
        # Two registrations of one PBS list the same snapshot: a finished listing wins.
        if at not in seen or (row["finished"] and not seen[at]["finished"]):
            seen[at] = row
    for task in running:
        if task.kind != "backup" or (task.ds[0], task.ds[1]) not in stores or not task.group:
            continue
        key = (*task.ds, task.ns, task.group)
        if not any(abs(at - task.started) <= _SNAP_TASK_SLACK for at in rows.get(key, {})):
            rows.setdefault(key, {})[task.started] = {"finished": False, "encrypted": None}
    if not rows:
        return {}

    # Backup events say how long a guest's backup took (and, for snapshots
    # listed before Sentinel stored it per copy, whether it was encrypted).
    places: dict[str, tuple[str, str, str]] = {}
    namespaces = {(k[0], k[1], k[2]) for k in rows}
    for conn in conns:
        host = hosts.get(conn["id"])
        for h, store, ns in namespaces:
            if h == host:
                places[connection_location(conn, store, ns)] = (h, store, ns)
    events: dict[tuple[GroupKey, datetime], Mapping[str, Any]] = {}
    oldest = min(min(v) for v in rows.values())
    for event in db.list_snapshot_states(oldest - timedelta(minutes=1)):
        for location in event["locations"] or ():
            place = places.get(location)
            if place:
                events[((*place, _group(event)), event["started_at"].replace(second=0, microsecond=0))] = event

    backups: dict[GroupKey, list[Mapping[str, Any]]] = {}
    for row in history.of("backup"):
        if row["ok"] and row["ended"] is not None and row["group"]:
            backups.setdefault((row["host"], row["store"], row["ns"], row["group"]), []).append(row)
    verifies: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    verify_ends: dict[tuple[str, str], datetime] = {}
    for row in history.of("verify"):
        if row["ok"] and row["ended"] is not None:
            verifies.setdefault((row["host"], row["store"]), []).append(row)
            verify_ends[(row["host"], row["upid"])] = row["ended"]

    def verified_at(key: GroupKey, at: datetime, upid: str | None) -> datetime:
        """When: the end of the verify task the manifest names, else of the
        latest successful verify of the group (or of the whole datastore)
        after the snapshot, else the named task's start, else the snapshot."""
        if upid and (key[0], upid) in verify_ends:
            return verify_ends[(key[0], upid)]
        ends = [
            r["ended"]
            for r in verifies.get((key[0], key[1]), ())
            if r["started"] >= at and (not r["group"] or (r["ns"], r["group"]) == (key[2], key[3]))
        ]
        return max(ends, default=None) or _upid_started(upid) or at

    result: dict[GroupKey, tuple[Snap, ...]] = {}
    for key, by_time in rows.items():
        snaps = []
        for at in sorted(by_time):
            row = by_time[at]
            event = events.get((key, at.replace(second=0, microsecond=0)))
            encrypted = row.get("encrypted")
            if encrypted is None and event is not None:
                encrypted = event["encrypted"]
            if not row["finished"]:  # still being written
                snaps.append(Snap(at, None, None, bool(encrypted)))
                continue
            ended = next((r["ended"] for r in backups.get(key, ()) if abs(r["started"] - at) <= _SNAP_TASK_SLACK), None)
            if ended is None and event and event["duration_seconds"]:
                ended = at + timedelta(seconds=int(event["duration_seconds"]))
            upid = row.get("verify_upid")
            here = verified_here(row.get("verify_state"), upid, own_nodes.get(key[0]), (key[0], key[1]) in pull_stores)
            snaps.append(Snap(at, ended, verified_at(key, at, upid) if here else None, bool(encrypted)))
        result[key] = tuple(snaps)
    return result


def _estimates(cluster_id: int, now: datetime) -> dict[int, tuple[int, int]]:
    """vmid -> (median of the last up to 5 incremental runs, last full read), seconds."""
    incremental: dict[int, list[int]] = {}
    full: dict[int, int] = {}
    for row in db.list_backup_durations(cluster_id, now - timedelta(days=DURATION_DAYS)):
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


def _observe_cluster(
    row: Mapping[str, Any],
    settings: Mapping[str, Any],
    tz: ZoneInfo,
    now: datetime,
    hosts: Mapping[int, str],
    routes: Mapping[int, Mapping[str, Any]],
) -> tuple[_ClusterPart, PowerTasks | None]:
    cid = row["id"]
    start = settings["start_time"] if isinstance(settings["start_time"], time) else _hhmm(settings["start_time"])
    cluster = Cluster(
        id=cid,
        mode=settings["mode"],
        day_start=day_start(now, tz, start),
        week_start=week_start(now, tz, start, int(settings["weekly_day"])),
        pause_until=None,
        stopped=False,
    )
    node_rows = db.list_nodes(cid)
    read = _read_cluster(row, [n["name"] for n in node_rows])
    readable = read.vzdump is not None
    nodes = [Node(cid, n["name"], readable and n["status"] == "online", None) for n in node_rows]

    vm_rows = db.list_cluster_guests(cid)
    plans, targets = page.load_plans(cid, vm_rows, settings)
    by_storage = {t["storage_id"]: t for t in targets}
    estimates = _estimates(cid, now)
    failures = db.count_backup_failures(cid, cluster.day_start)
    guests = []
    for vm in vm_rows:
        plan = plans[vm["vmid"]]
        target = None
        storage = by_storage.get(plan.storage) if plan.backup and plan.storage and not plan.problem else None
        if storage:
            host = proposal_store.target_host(storage, hosts)
            target = (host, storage["datastore"], storage.get("namespace") or "", _group(vm))
        route = routes.get(plan.route_id) if plan.route_id is not None else None
        incremental, full = estimates.get(vm["vmid"], (0, 0))
        attempts = failures.get(vm["vmid"], 0)
        guests.append(
            Guest(
                cluster_id=cid,
                vmid=vm["vmid"],
                group=_group(vm),
                node=vm["node_name"],
                plan=plan,
                target=target,
                offsite=_offsite(target, route) if target and route else None,
                route_id=plan.route_id,
                est_incremental_s=incremental,
                est_full_s=full,
                bitmap_intact=False,  # set once the snapshots are known
                attempts=min(attempts, 2),
                needs_attention=attempts >= 2,
            )
        )
    groups = {g.vmid: g.group for g in guests}
    tasks = [
        Task(
            kind="backup",
            ds=("", ""),  # filled from the PBS side when it is seen there
            ns="",
            group=groups.get(vmid, f"vm/{vmid}"),
            node=str(item.get("node") or ""),
            src=None,
            started=item.get("started_at") or now,
            ours=False,
            cluster_id=cid,
            upid=str(item.get("upid") or ""),
        )
        for vmid, item in sorted((read.vzdump or {}).items())
    ]
    return _ClusterPart(cluster, nodes, guests, tasks), read.power


def _bitmap_intact(g: Guest, snaps: Mapping[GroupKey, tuple[Snap, ...]], power: PowerTasks | None) -> bool:
    """A last backup to the current target that still exists and no guest
    start/stop since — as far as the cluster's task list reaches back."""
    if g.target is None or power is None:
        return False
    last = max((s.time for s in snaps.get(g.target, ())), default=None)
    if last is None or power.oldest is None or power.oldest > last:
        return False
    stopped = power.starts.get(g.vmid)
    return stopped is None or stopped < last


def _pbs_task(t: Mapping[str, Any], host: str, routes: list[Mapping[str, Any]]) -> Task:
    src = None
    if t["kind"] == "sync" and t.get("remote_store"):
        for r in routes:
            if (r["dst_host"], r["dst_store"]) == (host, t["store"]) and (r["remote_name"] or "") == t.get(
                "remote", ""
            ):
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
    )


def _merge_backups(pve: list[Task], pbs: list[Task], guests: list[Guest]) -> list[Task]:
    """One backup is one task: a PVE vzdump takes the datastore of the PBS
    writer of the same group (the guest's target first); a writer matched
    this way is dropped. What only one side sees stays as it is."""
    targets = {(g.cluster_id, g.group): g.target for g in guests}
    writers = [t for t in pbs if t.kind == "backup"]
    taken: set[int] = set()
    merged = []
    for task in pve:
        target = targets.get((task.cluster_id, task.group))
        candidates = [i for i, w in enumerate(writers) if i not in taken and w.group == task.group]
        exact = [i for i in candidates if target and (*writers[i].ds, writers[i].ns) == target[:3]]
        pick = (exact or candidates or [None])[0]
        if pick is None:
            merged.append(task)
            continue
        taken.add(pick)
        w = writers[pick]
        merged.append(
            Task("backup", w.ds, w.ns, task.group, task.node, None, task.started, False, task.cluster_id, task.upid)
        )
    rest = [t for t in pbs if t.kind != "backup"] + [w for i, w in enumerate(writers) if i not in taken]
    return merged + rest


def observe(now: datetime) -> State:
    return observe_full(now).state


def observe_full(now: datetime) -> Observation:
    with quiet_reads():
        return _observe(now)


def _observe(now: datetime) -> Observation:
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    clusters = {c["id"]: c for c in db.list_clusters()}
    settings = {s["cluster_id"]: s for s in db.list_conductor_clusters() if s["cluster_id"] in clusters}
    stored_ds = {(d["pbs_host"], d["store"]): d for d in db.list_conductor_datastores()}
    connections = db.list_pbs_connections()
    hosts = {c["id"]: job_view.pbs_host(c["api_url"]) for c in connections}
    route_rows = db.list_conductor_routes()
    routes = {r["id"]: r for r in route_rows}

    parts: list[_ClusterPart] = []
    powers: dict[int, PowerTasks | None] = {}
    for cid, s in sorted(settings.items()):
        if s["mode"] == "off":
            continue
        try:
            part, power = _observe_cluster(clusters[cid], s, tz, now, hosts, routes)
        except Exception:
            logger.exception("Conductor: observing cluster %s failed; it is left out of this cycle", cid)
            continue
        parts.append(part)
        powers[cid] = power
    guests = [g for p in parts for g in p.guests]

    # The datastores that matter: Sentinel's own duties and where guests back up and copy to.
    stores: set[DsKey] = {k for k, d in stored_ds.items() if d["mode"] != "off"}
    stores |= {(g.target[0], g.target[1]) for g in guests if g.target}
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
    for host in sorted({k[0] for k in relevant}):
        try:
            running = _read_pbs(host, by_host.get(host, []))
        except Exception:
            logger.exception("Conductor: reading PBS %s failed", host)
            running = None
        if running is None:
            continue
        readable.add(host)
        pbs_tasks += [_pbs_task(t, host, route_rows) for t in running]
    tasks = _merge_backups([t for p in parts for t in p.tasks], pbs_tasks, guests)

    observed_ids = [c["id"] for c in connections if hosts[c["id"]] in {k[0] for k in relevant}]
    history = _history(observed_ids, hosts, now)
    upids: dict[str, list[str]] = {}
    for row in history.rows:
        upids.setdefault(row["host"], []).append(row["upid"])
    for t in pbs_tasks:
        upids.setdefault(t.ds[0], []).append(t.upid)
    pulled = {(h, store) for h, store, _ns in proposal_store.pull_targets(route_rows, hosts=hosts)}
    snaps = _snapshots(
        stores, [c for c in connections if c["id"] in observed_ids], hosts, history, pulled, pbs_nodes(upids), tasks
    )
    guests = [replace(g, bitmap_intact=_bitmap_intact(g, snaps, powers.get(g.cluster_id))) for g in guests]

    gc_rows: dict[DsKey, list[Mapping[str, Any]]] = {}
    for row in history.of("gc"):
        gc_rows.setdefault((row["host"], row["store"]), []).append(row)
    gc_est = {k: _duration(r) for k, rows in gc_rows.items() if (r := _latest_ok(rows))}
    datastores = []
    for key in sorted(relevant):
        row = stored_ds.get(key) or db.datastore_defaults(*key)
        last_gc = _latest_ok(gc_rows.get(key, ()))
        datastores.append(
            Datastore(
                key=key,
                mode=row["mode"],
                slow=bool(row["slow"]),
                gc_interval_days=int(row["gc_interval_days"]),
                verify_recheck_days=int(row["verify_recheck_days"]),
                last_gc_end=last_gc["ended"] if last_gc else None,
                known=key[0] in readable,
            )
        )

    last_prune, not_before, verify_est = _group_history(history, snaps)
    last_sync, sync_failures = _sync_history(history, guests)
    for key, until in sync_failures.items():
        not_before[("sync", key)] = until

    state = State(
        now=now,
        clusters=tuple(p.cluster for p in parts),
        nodes=tuple(n for p in parts for n in p.nodes),
        guests=tuple(guests),
        datastores=tuple(datastores),
        snaps=snaps,
        last_prune=last_prune,
        routes=tuple(_route(r, now, tz) for r in route_rows),
        tasks=tuple(tasks),
        pulls_per_direction=db.list_conductor_pbs(),
        sync_est_s={},  # a pull runs per namespace: no duration per group is stored
        last_sync=last_sync,
        not_before=not_before,
    )
    return Observation(state, verify_est, gc_est)


def _route(r: Mapping[str, Any], now: datetime, tz: ZoneInfo) -> Route:
    windows = r["windows"] or DEFAULT_WINDOWS
    is_open, end = in_window(windows, now, tz)
    return Route(
        id=r["id"],
        src=(r["src_host"], r["src_store"], r["src_ns"] or ""),
        dst=(r["dst_host"], r["dst_store"], r["dst_ns"] or ""),
        window_open=is_open,
        window_end=end,
        cycle_start=cycle_start(now, tz, r["cycle_start"] or DEFAULT_CYCLE),
        longest_window_s=longest_window_s(windows),
    )


def _group_history(
    history: _History, snaps: Mapping[GroupKey, tuple[Snap, ...]]
) -> tuple[dict[GroupKey, datetime], dict[tuple[str, GroupKey], datetime], dict[GroupKey, int]]:
    """last_prune (start of the last successful prune: what is written during
    it is not covered), back-off after failed prunes and verifies, and the
    duration of each group's last successful verify."""
    groups_of_store: dict[DsKey, list[GroupKey]] = {}
    for key in snaps:
        groups_of_store.setdefault((key[0], key[1]), []).append(key)
    last_prune: dict[GroupKey, datetime] = {}
    runs: dict[tuple[str, GroupKey], list[tuple[datetime, datetime | None, bool | None]]] = {}
    verify_est: dict[GroupKey, int] = {}
    for row in sorted(history.rows, key=lambda r: r["started"]):
        if row["kind"] not in ("prune", "verify"):
            continue
        if row["group"]:
            keys = [(row["host"], row["store"], row["ns"], row["group"])]
        else:  # a job for the whole datastore (prune job, verification job)
            keys = groups_of_store.get((row["host"], row["store"]), []) if row["kind"] == "prune" else []
        for key in keys:
            if row["kind"] == "prune" and row["ok"]:
                last_prune[key] = max(last_prune.get(key, row["started"]), row["started"])
            if row["group"]:
                runs.setdefault((row["kind"], key), []).append((row["started"], row["ended"], row["ok"]))
            if row["kind"] == "verify" and row["ok"] and row["ended"] is not None and row["group"]:
                verify_est[key] = _duration(row)
    not_before = {k: until for k, seq in runs.items() if (until := backoff_until(seq)) is not None}
    return last_prune, not_before, verify_est


def _sync_history(history: _History, guests: list[Guest]) -> tuple[dict[GroupKey, datetime], dict[GroupKey, datetime]]:
    """Per offsite group: the end of the last successful pull into its
    namespace (a pull job copies a whole namespace) and the back-off after
    failed ones. A one-off pull names no namespace: it counts for the datastore."""
    offsite = {g.offsite for g in guests if g.offsite}
    last: dict[GroupKey, datetime] = {}
    runs: dict[GroupKey, list[tuple[datetime, datetime | None, bool | None]]] = {}
    for row in history.of("sync"):
        for key in offsite:
            if (key[0], key[1]) != (row["host"], row["store"]) or not _under(key[2], row["ns"]):
                continue
            runs.setdefault(key, []).append((row["started"], row["ended"], row["ok"]))
            if row["ok"] and row["ended"] is not None:
                last[key] = max(last.get(key, row["ended"]), row["ended"])
    failures = {k: until for k, seq in runs.items() if (until := backoff_until(seq)) is not None}
    return last, failures
