"""A simulated world for the conductor's planner (pure: no I/O, no real clock).

`World` holds clusters, nodes, guests, datastores and routes plus a clock.
Every cycle `state()` builds a complete `State` from it, the planner decides,
`apply()` starts or aborts virtual tasks and `advance()` moves the clock: a
task whose duration elapsed finishes and leaves the trace a real task leaves
(a snapshot, verify marks, a last-sync stamp, a GC end). `run()` loops that and
records every task interval in `history`, so scenario tests can check whole
nights and weeks. The later dry run builds on the same world.

Time is timezone-aware UTC throughout; wall-clock settings (cluster start,
route windows and cycle start) are local to `World.tz`.

Observer contract it plays (model.Snap): a running backup shows its unfinished
snapshot (no end, unverified); `Snap.verified` is reported only for a
verification that ran on the snapshot's own PBS. A pull copies the source's
verify state, as PBS does, so a copy carries the source's mark internally
(`SimSnap.verified_on`) but appears unverified until it is verified there.

Executor contract it plays: a verify takes the action's parameters as PBS
does. With `ignore_verified` PBS skips every snapshot that carries a stored
verification of any origin or outcome (a pulled copy's mark, a failed state)
unless whole days since it exceed `outdated_after_days`; without it every
snapshot named (or, with none named, every finished snapshot of the group) is
verified. A snapshot `corrupt()` marks fails its next verification (the task
then fails too, as on PBS). A prune keeps the
newest `keep["keep-last"]` finished snapshots and is refused without `keep`.
A stop aborts what Backup Sentinel started, never a GC.
"""

from __future__ import annotations

import copy
import random
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.services.conductor import cadence as hourly_cadence
from app.services.conductor import maintenance, planner
from app.services.conductor.model import (
    Action,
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
from app.services.conductor.settings import (
    DEFAULT_WINDOWS,
    GC_INTERVAL_DAYS,
    START_TIME,
    VERIFY_RECHECK_DAYS,
    GuestPlan,
    in_window,
    next_window_start,
)

BERLIN = ZoneInfo("Europe/Berlin")
_WEEK_MINUTES = 7 * 24 * 60
BACKOFF = timedelta(hours=1)  # a failed sync/verify waits this long (observer's back-off)


@dataclass
class SimCluster:
    id: int
    start_time: str = START_TIME  # local start of the backup day
    weekly_day: int = 4  # Friday: start of the backup week
    mode: str = "active"
    night_end: str | None = None  # stage 3: the night window's end ("07:00"); None = no window
    hourly_start: str = "07:00"  # stage 3 (D1): the daytime window of the hourly cadence
    hourly_end: str = "19:00"
    pause_until: datetime | None = None
    stopped: bool = False
    # maintenance windows (start, end, reason) in UTC: the cluster's `Cluster.maintenance` (merged)
    maintenance: list[tuple[datetime, datetime, str]] = field(default_factory=list)


@dataclass
class SimNode:
    cluster_id: int
    name: str
    online: bool = True
    maintenance_until: datetime | None = None


@dataclass
class SimGuest:
    cluster_id: int
    vmid: int
    node: str
    target: GroupKey | None
    inc_s: int  # real duration of an incremental backup (bitmap intact)
    full_s: int  # real duration of a full read
    cadence: str = "daily"
    backup: bool = True
    offsite: GroupKey | None = None
    hourly_every: int | None = None  # stage 3 (D1): N of an hourly guest
    hourly_nightly: bool = True
    route_id: int | None = None
    sync_s: int = 3600  # real duration of a pull
    encrypted: bool = True
    bitmap_intact: bool = True
    # What the planner is told (history-based estimates); None = the real duration.
    est_inc_s: int | None = None
    est_full_s: int | None = None
    est_sync_s: int | None = None  # 0 = no history (unknown)
    jitter: float = 0.0  # a backup takes its duration * (1 +- jitter), drawn per run

    @property
    def group(self) -> str:
        return f"vm/{self.vmid}"


@dataclass
class SimDatastore:
    key: DsKey
    slow: bool = False
    mode: str = "active"
    gc_interval_days: int = GC_INTERVAL_DAYS
    verify_recheck_days: int = VERIFY_RECHECK_DAYS
    verify_every_days: int = 0  # as model.Datastore: 0 = no cadence
    last_gc_end: datetime | None = None
    known: bool = True
    gc_s: int = 2 * 3600
    verify_snap_s: int = 300  # verifying one snapshot
    keep: int = 10  # simple retention: keep the newest N snapshots of a group (State.retention keep-last)


@dataclass
class SimRoute:
    id: int
    src: tuple[str, str, str]
    dst: tuple[str, str, str]
    windows: list[dict] = field(default_factory=lambda: copy.deepcopy(DEFAULT_WINDOWS))
    cycle: tuple[int, str] = (4, "18:00")  # weekly cycle start (local)


@dataclass
class RunningTask:
    kind: str
    ds: DsKey
    ns: str
    group: str
    node: str
    src: DsKey | None
    started: datetime
    ends: datetime  # started + duration: its remaining duration is ends - now
    ours: bool
    cluster_id: int | None
    upid: str
    fail: bool = False
    vmid: int | None = None
    encrypted: bool = True  # backup: what it writes
    pull_snap: SimSnap | None = None  # sync: what it copies (fixed at start)
    verify_scope: tuple[datetime, ...] = ()  # verify: snapshot times, in verify order
    verify_snap_s: int = 0
    route_id: int | None = None

    @property
    def key(self) -> GroupKey | None:
        return (self.ds[0], self.ds[1], self.ns, self.group) if self.group else None


@dataclass(frozen=True)
class SimSnap:
    """A snapshot as the PBS stores it. `verified_on`: the PBS whose verify task
    set `verified` (a pulled copy keeps its source's)."""

    time: datetime
    ended: datetime | None
    verified: datetime | None
    encrypted: bool
    verified_on: str | None = None
    failed_at: datetime | None = None  # its last verification (on its own PBS) failed then
    protected: bool = False  # never pruned; a pull does NOT copy it (seen live, PBS 4.2)


@dataclass
class Hold:
    """An operator switch or maintenance, for invariants: kind pause | stop
    (target cluster id, None = global), pbs (host), node ((cluster id, name))."""

    kind: str
    target: object
    start: datetime
    end: datetime | None  # None: until continue / off

    def holds(self, at: datetime) -> bool:
        return self.start <= at and (self.end is None or at < self.end)


@dataclass(frozen=True)
class Interval:
    """One task's life, for invariants over time. `end` None: still running."""

    kind: str
    ds: DsKey
    node: str
    group: GroupKey | None
    src: DsKey | None
    start: datetime
    end: datetime | None
    ours: bool
    aborted: bool = False
    aborted_by: str = ""  # planner | stop | node_offline
    failed: bool = False
    cluster_id: int | None = None
    route_id: int | None = None


def _hhmm(value: str) -> time:
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


def _last_local(now: datetime, tz: ZoneInfo, at: str, weekday: int | None = None) -> datetime:
    """The latest local wall-clock `at` (on `weekday`, if given) not after `now`, in UTC."""
    local = now.astimezone(tz)
    day = local.date()
    if weekday is not None:
        day -= timedelta(days=(local.weekday() - weekday) % 7)
    step = timedelta(days=7 if weekday is not None else 1)
    while True:
        candidate = datetime.combine(day, _hhmm(at), tzinfo=tz).astimezone(UTC)
        if candidate <= now:
            return candidate
        day -= step


def longest_window_s(windows: list[dict]) -> int | None:
    def minute(wt: list) -> int:
        hours, minutes = wt[1].split(":")
        return int(wt[0]) * 1440 + int(hours) * 60 + int(minutes)

    lengths = [((minute(w["to"]) - minute(w["from"])) % _WEEK_MINUTES or _WEEK_MINUTES) * 60 for w in windows]
    return max(lengths, default=None)


class World:
    def __init__(self, now: datetime, *, tz: ZoneInfo = BERLIN, seed: int = 0):
        self.now = now
        self.tz = tz
        self.rng = random.Random(seed)  # backup duration jitter only
        self.clusters: dict[int, SimCluster] = {}
        self.nodes: dict[tuple[int, str], SimNode] = {}
        self.guests: dict[tuple[int, int], SimGuest] = {}
        self.datastores: dict[DsKey, SimDatastore] = {}
        self.routes: dict[int, SimRoute] = {}
        self.pulls_per_direction: dict[str, int] = {}
        self.pulls_per_link: dict[str, int] = {}
        self.snaps: dict[GroupKey, list[SimSnap]] = {}  # finished snapshots as stored
        self.no_retention: set[GroupKey] = set()  # groups the observer resolves no retention for
        self.corrupted: dict[tuple[GroupKey, datetime], int] = {}  # snapshot -> verifications left to fail
        self.verify_attempts: list[tuple[datetime, GroupKey, datetime, bool]] = []  # (at, group, snapshot, ok)
        self.last_prune: dict[GroupKey, datetime] = {}
        # (group, snapshot time) Backup Sentinel protected itself -> the source namespace it was set for
        self.own_protected: dict[tuple[GroupKey, datetime], tuple[str, str, str]] = {}
        self.last_sync: dict[GroupKey, datetime] = {}
        self.verify_est: dict[GroupKey, int] = {}  # group -> seconds its last successful verify took
        self.last_verify_start: dict[DsKey, datetime] = {}  # datastore -> start of the latest verify there
        self.not_before: dict[tuple[str, GroupKey], datetime] = {}
        # (cluster_id, vmid) -> (backup day start, failures in that day)
        self.failures: dict[tuple[int, int], tuple[datetime, int]] = {}
        self.pbs_maintenance: dict[str, datetime] = {}
        self.global_pause_until: datetime | None = None
        self.global_stopped = False
        self.tasks: list[RunningTask] = []
        self.holds: list[Hold] = []
        self.history: list[Interval] = []
        self.prunes: list[tuple[datetime, GroupKey]] = []
        self.rejected: list[tuple[datetime, Action, str]] = []  # what a real API would refuse
        self.log: list[tuple[datetime, Action]] = []
        self._fail: dict[tuple[str, int], int] = {}
        self._events: list[tuple[datetime, int, Callable[[World], None]]] = []
        self._upids = 0
        self.step_s = 60  # of the last run
        self.run_started: datetime | None = None  # start of the first run

    # --- configuration ---

    def add_cluster(self, cid: int = 1, **kw) -> SimCluster:
        self.clusters[cid] = SimCluster(cid, **kw)
        return self.clusters[cid]

    def add_node(self, name: str, cluster_id: int = 1, **kw) -> SimNode:
        self.nodes[(cluster_id, name)] = SimNode(cluster_id, name, **kw)
        return self.nodes[(cluster_id, name)]

    def add_datastore(self, key: DsKey, **kw) -> SimDatastore:
        self.datastores[key] = SimDatastore(key, **kw)
        return self.datastores[key]

    def add_route(self, rid: int, src: tuple[str, str, str], dst: tuple[str, str, str], **kw) -> SimRoute:
        self.routes[rid] = SimRoute(rid, src, dst, **kw)
        return self.routes[rid]

    def add_guest(
        self, vmid: int, node: str, ds: DsKey, *, cluster_id: int = 1, ns: str = "", route: int | None = None, **kw
    ) -> SimGuest:
        """With `route`, the guest's offsite group lies in that route's target."""
        target = (ds[0], ds[1], ns, f"vm/{vmid}")
        offsite = None
        if route is not None:
            dst = self.routes[route].dst
            offsite = (dst[0], dst[1], dst[2], f"vm/{vmid}")
        g = SimGuest(cluster_id, vmid, node, target, offsite=offsite, route_id=route, **kw)
        self.guests[(cluster_id, vmid)] = g
        return g

    def guest(self, vmid: int, cluster_id: int = 1) -> SimGuest:
        return self.guests[(cluster_id, vmid)]

    def add_snapshot(
        self, key: GroupKey, start: datetime, ended: datetime | None, *, verified=None, encrypted=True, verified_on=None
    ) -> None:
        """`verified_on` defaults to the group's own PBS when `verified` is set."""
        if verified is not None and verified_on is None:
            verified_on = key[0]
        self.snaps.setdefault(key, []).append(SimSnap(start, ended, verified, encrypted, verified_on))
        self.snaps[key].sort(key=lambda s: s.time)

    def seed(self, days: int = 2, *, synced: bool = False) -> None:
        """Give every backup-enabled guest a verified snapshot in each of the
        last `days` backup days (weeks) - an hour after their start, never
        after now - an offsite copy of the oldest, prune stamps, and a last
        pull before the current route cycle (in it, with `synced`)."""
        for g in self.guests.values():
            if not g.backup or g.target is None:
                continue
            weekly = g.cadence == "weekly"
            begin = self.week_start if weekly else self.day_start
            day = begin(g.cluster_id, self.now)
            if day + timedelta(hours=1) > self.now:  # that snapshot would not have ended yet
                day = begin(g.cluster_id, day - timedelta(seconds=1))
            step = timedelta(days=7 if weekly else 1)
            for k in range(days - 1, -1, -1):
                ended = day - k * step + timedelta(hours=1)
                start = ended - timedelta(seconds=g.inc_s)
                self.add_snapshot(g.target, start, ended, verified=ended + timedelta(minutes=30), encrypted=g.encrypted)
            self.last_prune[g.target] = self.now
            if g.offsite is not None and g.route_id is not None:
                oldest = self.snaps[g.target][0]  # the last pull's copy, verified on the offsite PBS since
                self.add_snapshot(g.offsite, oldest.time, oldest.ended, verified=oldest.verified, encrypted=g.encrypted)
                self.last_prune[g.offsite] = self.now
                cycle = self.cycle_start(g.route_id)
                self.last_sync[g.offsite] = cycle if synced else cycle - timedelta(days=6)

    def set_protected(self, key: GroupKey, time: datetime, protected: bool = True) -> None:
        """A human (or the PBS UI) sets the flag of one snapshot."""
        self.snaps[key] = [replace(s, protected=protected) if s.time == time else s for s in self.snaps[key]]

    # --- derived per cycle ---

    def day_start(self, cluster_id: int, at: datetime | None = None) -> datetime:
        c = self.clusters[cluster_id]
        return _last_local(at or self.now, self.tz, c.start_time)

    def _night_end(self, c: SimCluster) -> datetime | None:
        """The end of the current backup day's night window (the planner's `Cluster.night_end`)."""
        if c.night_end is None:
            return None
        hours, minutes = (int(x) for x in c.night_end.split(":"))
        local = self.day_start(c.id).astimezone(self.tz)
        for ahead in range(3):
            candidate = datetime.combine(local.date() + timedelta(days=ahead), time(hours, minutes), tzinfo=self.tz)
            if candidate.astimezone(UTC) > self.day_start(c.id):
                return candidate.astimezone(UTC)
        return None

    def week_start(self, cluster_id: int, at: datetime | None = None) -> datetime:
        c = self.clusters[cluster_id]
        return _last_local(at or self.now, self.tz, c.start_time, c.weekly_day)

    def cycle_start(self, route_id: int, at: datetime | None = None) -> datetime:
        r = self.routes[route_id]
        return _last_local(at or self.now, self.tz, r.cycle[1], r.cycle[0])

    def window(self, route_id: int, at: datetime | None = None) -> tuple[bool, datetime | None]:
        return in_window(self.routes[route_id].windows, at or self.now, self.tz)

    def _attempts(self, g: SimGuest) -> int:
        day, count = self.failures.get((g.cluster_id, g.vmid), (None, 0))
        return count if day == self.day_start(g.cluster_id) else 0

    def snapshots(self, key: GroupKey) -> tuple[Snap, ...]:
        """The group as the observer reports it: verified only where verified
        on its own PBS, plus the unfinished snapshot of a running backup."""
        out = [
            Snap(
                s.time,
                s.ended,
                s.verified if s.verified_on == key[0] else None,
                s.encrypted,
                s.failed_at if s.verified is None else None,
                s.protected,
            )
            for s in self.snaps.get(key, ())
        ]
        for t in self.tasks:
            if t.kind == "backup" and t.key == key:
                out.append(Snap(t.started, None, None, t.encrypted))
        return tuple(sorted(out, key=lambda s: s.time))

    def observed_snaps(self) -> dict[GroupKey, tuple[Snap, ...]]:
        keys = {k for k, v in self.snaps.items() if v} | {t.key for t in self.tasks if t.kind == "backup"}
        return {k: self.snapshots(k) for k in sorted(keys)}

    def state(self) -> State:
        """A complete, fresh observation of the world (nothing cached)."""
        now = self.now
        clusters = tuple(
            Cluster(
                id=c.id,
                mode=c.mode,
                day_start=self.day_start(c.id),
                week_start=self.week_start(c.id),
                pause_until=c.pause_until,
                maintenance=tuple(
                    maintenance.merged(
                        maintenance.Occurrence(0, start, end, reason, end) for start, end, reason in c.maintenance
                    )
                ),
                stopped=c.stopped,
                night_end=self._night_end(c),
            )
            for c in self.clusters.values()
        )
        nodes = tuple(Node(n.cluster_id, n.name, n.online, n.maintenance_until) for n in self.nodes.values())
        guests = []
        for g in self.guests.values():
            attempts = self._attempts(g)
            gplan = GuestPlan(
                backup=g.backup,
                storage=g.target[1] if g.target else None,
                cadence=g.cadence,
                route_id=g.route_id,
                fleecing="",
                retention_override=None,
                problem=None if g.target else "no_default_target",
                hourly_every=g.hourly_every if g.cadence == "hourly" else None,
                hourly_nightly=g.hourly_nightly,
            )
            c = self.clusters[g.cluster_id]
            slot = (
                hourly_cadence.hourly_slot(now, self.tz, g.hourly_every or 1, c.hourly_start, c.hourly_end)
                if g.cadence == "hourly"
                else None
            )
            guests.append(
                Guest(
                    cluster_id=g.cluster_id,
                    vmid=g.vmid,
                    group=g.group,
                    node=g.node,
                    plan=gplan,
                    target=g.target,
                    offsite=g.offsite,
                    route_id=g.route_id,
                    est_incremental_s=g.inc_s if g.est_inc_s is None else g.est_inc_s,
                    est_full_s=g.full_s if g.est_full_s is None else g.est_full_s,
                    bitmap_intact=g.bitmap_intact,
                    attempts=attempts,
                    needs_attention=attempts >= 2,
                    hourly_slot=slot,
                )
            )
        datastores = tuple(
            Datastore(
                key=d.key,
                mode=d.mode,
                slow=d.slow,
                gc_interval_days=d.gc_interval_days,
                verify_recheck_days=d.verify_recheck_days,
                verify_every_days=d.verify_every_days,
                last_gc_end=d.last_gc_end,
                known=d.known,
                pull_namespaces=self.pull_namespaces(d.key),
            )
            for d in self.datastores.values()
        )
        routes = []
        for r in self.routes.values():
            open_, end = self.window(r.id)
            routes.append(
                Route(
                    id=r.id,
                    src=r.src,
                    dst=r.dst,
                    window_open=open_,
                    window_end=end,
                    cycle_start=self.cycle_start(r.id),
                    longest_window_s=longest_window_s(r.windows),
                    next_open=None if open_ else next_window_start(r.windows, now, self.tz),
                )
            )
        sync_est = {}
        for g in self.guests.values():
            if g.offsite is not None:
                est = g.sync_s if g.est_sync_s is None else g.est_sync_s
                if est:
                    sync_est[g.offsite] = est
        tasks = tuple(
            Task(
                kind=t.kind,
                ds=t.ds,
                ns=t.ns,
                group=t.group,
                node=t.node,
                src=t.src,
                started=t.started,
                ours=t.ours,
                cluster_id=t.cluster_id,
                upid=t.upid,
            )
            for t in self.tasks
        )
        snaps = self.observed_snaps()
        retention = {k: keep for k in snaps if (keep := self.retention_of(k)) is not None}
        return State(
            now=now,
            clusters=clusters,
            nodes=nodes,
            guests=tuple(guests),
            datastores=datastores,
            snaps=snaps,
            last_prune=dict(self.last_prune),
            routes=tuple(routes),
            tasks=tasks,
            pbs_maintenance=dict(self.pbs_maintenance),
            pulls_per_direction=dict(self.pulls_per_direction),
            pulls_per_link=dict(self.pulls_per_link),
            sync_est_s=sync_est,
            global_pause_until=self.global_pause_until,
            global_stopped=self.global_stopped,
            last_sync=dict(self.last_sync),
            not_before=dict(self.not_before),
            retention=retention,
            own_protected=dict(self.own_protected),
            copies=planner.copies_of(guests),
            verify_est_s=dict(self.verify_est),
            last_verify_start=dict(self.last_verify_start),
        )

    def retention_of(self, key: GroupKey) -> dict[str, int] | None:
        """What the observer resolves for the group: keep-last of its datastore, unless in `no_retention`."""
        if key in self.no_retention or key[:2] not in self.datastores:
            return None
        return {"keep-last": self.datastores[key[:2]].keep}

    def corrupt(self, key: GroupKey, time: datetime, times: int = 1) -> None:
        """The next `times` verifications of that snapshot fail."""
        self.corrupted[(key, time)] = self.corrupted.get((key, time), 0) + times

    def pull_namespaces(self, key: DsKey) -> frozenset[str]:
        """The namespaces of a datastore a route pulls into."""
        return frozenset(r.dst[2] for r in self.routes.values() if r.dst[:2] == key)

    # --- acting ---

    def _upid(self, kind: str) -> str:
        self._upids += 1
        return f"UPID:sim:{self._upids:08X}:{kind}:"

    def _guest_by(self, cluster_id: int | None, attr: str, key: GroupKey) -> SimGuest | None:
        for g in self.guests.values():
            if getattr(g, attr) == key and (cluster_id is None or g.cluster_id == cluster_id):
                return g
        return None

    def _take_failure(self, kind: str, vmid: int | None) -> bool:
        if vmid is None or not self._fail.get((kind, vmid)):
            return False
        self._fail[(kind, vmid)] -= 1
        return True

    def apply(self, actions: Iterable[Action]) -> None:
        for a in actions:
            self.log.append((self.now, a))
            handler = getattr(self, f"_do_{a.kind}")
            handler(a)

    def _reject(self, a: Action, why: str) -> None:
        self.rejected.append((self.now, a, why))

    def _start(self, a: Action, kind: str, seconds: int, **kw) -> RunningTask:
        t = RunningTask(
            kind=kind,
            ds=a.ds,
            ns=a.ns,
            group=a.group,
            node=a.node,
            src=a.src,
            started=self.now,
            ends=self.now + timedelta(seconds=max(1, seconds)),
            ours=True,
            cluster_id=a.cluster_id,
            upid=self._upid(kind),
            route_id=a.route_id,
            **kw,
        )
        self.tasks.append(t)
        return t

    def _do_start_backup(self, a: Action) -> None:
        key = (a.ds[0], a.ds[1], a.ns, a.group)
        g = self._guest_by(a.cluster_id, "target", key)
        if g is None:
            return self._reject(a, "no such guest")
        node = self.nodes.get((g.cluster_id, a.node))
        if a.node != g.node or node is None or not node.online:
            return self._reject(a, "guest not on that node or node offline")
        seconds = g.inc_s if g.bitmap_intact else g.full_s
        if g.jitter:
            seconds = round(seconds * (1 + self.rng.uniform(-g.jitter, g.jitter)))
        self._start(a, "backup", seconds, vmid=g.vmid, encrypted=g.encrypted, fail=self._take_failure("backup", g.vmid))

    def _do_start_sync(self, a: Action) -> None:
        key = (a.ds[0], a.ds[1], a.ns, a.group)
        g = self._guest_by(a.cluster_id, "offsite", key)
        if g is None:
            return self._reject(a, "no such offsite group")
        # transfer-last=1, verified-only, encrypted-only: the source PBS reads its
        # manifests, so a verify mark of any origin counts there.
        source = [
            s for s in self.snaps.get(g.target, ()) if s.ended is not None and s.verified is not None and s.encrypted
        ]
        if not source:
            return self._reject(a, "no verified and encrypted snapshot to pull")
        pull = max(source, key=lambda s: s.time)
        self._start(a, "sync", g.sync_s, vmid=g.vmid, pull_snap=pull, fail=self._take_failure("sync", g.vmid))

    def _passes_filter(self, s: SimSnap, a: Action) -> bool:
        """PBS's verify filter, at every scope: with ignore-verified a snapshot
        with any stored verification (wherever it was set) is skipped unless
        older than outdated-after."""
        if s.ended is None:  # unfinished: nothing to verify
            return False
        last = s.verified if s.verified is not None else s.failed_at  # a failed state is a stored state too
        if not a.ignore_verified or last is None:
            return True
        return a.outdated_after_days is not None and (self.now - last) // timedelta(days=1) > a.outdated_after_days

    def _do_start_verify(self, a: Action) -> None:
        d = self.datastores[a.ds]
        key = (a.ds[0], a.ds[1], a.ns, a.group)
        named = set(a.snapshots)
        if named - {s.time for s in self.snaps.get(key, ())}:
            return self._reject(a, "no such snapshot")
        candidates = [s for s in self.snaps.get(key, ()) if not named or s.time in named]
        # PBS walks a group newest first.
        scope = tuple(sorted((s.time for s in candidates if self._passes_filter(s, a)), reverse=True))
        g = self._guest_by(None, "target", key) or self._guest_by(None, "offsite", key)
        vmid = g.vmid if g else None
        self.last_verify_start[a.ds] = self.now
        self._start(
            a,
            "verify",
            len(scope) * d.verify_snap_s,
            vmid=vmid,
            verify_scope=scope,
            verify_snap_s=d.verify_snap_s,
            fail=self._take_failure("verify", vmid),
        )

    def _do_start_gc(self, a: Action) -> None:
        self._start(a, "gc", self.datastores[a.ds].gc_s)

    def _do_prune(self, a: Action) -> None:
        """Synchronous: stamps the prune and keeps the newest N finished
        snapshots (never the newest); an unfinished one is left alone, and so is
        a protected one (it takes no keep slot)."""
        key = (a.ds[0], a.ds[1], a.ns, a.group)
        if not a.keep or not a.keep.get("keep-last"):
            return self._reject(a, "prune without a retention")
        keep = max(1, int(a.keep["keep-last"]))
        snaps = sorted(self.snaps.get(key, ()), key=lambda s: s.time)
        done = [s for s in snaps if s.ended is not None and not s.protected]
        kept = [s for s in snaps if s.ended is None or s.protected]
        self.snaps[key] = sorted(kept + done[-keep:], key=lambda s: s.time)
        self.last_prune[key] = self.now
        self.prunes.append((self.now, key))

    def _do_protect(self, a: Action, protected: bool = True) -> None:
        """Synchronous, one snapshot: PBS answers 400 for one that does not exist."""
        key = (a.ds[0], a.ds[1], a.ns, a.group)
        if len(a.snapshots) != 1 or not any(s.time == a.snapshots[0] for s in self.snaps.get(key, ())):
            return self._reject(a, "no such snapshot")
        self.set_protected(key, a.snapshots[0], protected)
        if protected:
            self.own_protected[(key, a.snapshots[0])] = (*(a.src or ("", "")), a.src_ns)
        else:
            self.own_protected.pop((key, a.snapshots[0]), None)

    def _do_unprotect(self, a: Action) -> None:
        self._do_protect(a, protected=False)

    def _do_abort(self, a: Action) -> None:
        for t in self.tasks:
            if t.upid == a.upid:
                self._end(t, self.now, aborted_by="planner")
                return
        self._reject(a, "no such task")

    # --- the clock ---

    def advance(self, seconds: int) -> None:
        until = self.now + timedelta(seconds=seconds)
        while True:
            due = [t for t in self.tasks if t.ends <= until]
            if not due:
                break
            t = min(due, key=lambda t: (t.ends, t.upid))
            self.now = max(self.now, t.ends)
            self._end(t, t.ends)
        self.now = until

    def _end(self, t: RunningTask, at: datetime, *, aborted_by: str = "") -> None:
        self.tasks.remove(t)
        failed = t.fail and not aborted_by
        if t.kind == "verify":
            self._verify_done(t, at, complete=not aborted_by and not t.fail)
        elif not aborted_by:
            getattr(self, f"_finish_{t.kind}")(t, at)
        self.history.append(
            Interval(
                kind=t.kind,
                ds=t.ds,
                node=t.node,
                group=t.key,
                src=t.src,
                start=t.started,
                end=at,
                ours=t.ours,
                aborted=bool(aborted_by),
                aborted_by=aborted_by,
                failed=failed,
                cluster_id=t.cluster_id,
                route_id=t.route_id,
            )
        )

    def _finish_backup(self, t: RunningTask, at: datetime) -> None:
        g = self._guest_by(t.cluster_id, "target", t.key)
        if t.fail:
            cid, vmid = (g.cluster_id, g.vmid) if g else (t.cluster_id, t.vmid)
            day = self.day_start(cid, at)
            prev_day, count = self.failures.get((cid, vmid), (None, 0))
            self.failures[(cid, vmid)] = (day, count + 1 if prev_day == day else 1)
            return  # the bitmap survives a failed backup
        self.add_snapshot(t.key, t.started, at, encrypted=t.encrypted)
        if g is not None:
            g.bitmap_intact = True

    def _finish_sync(self, t: RunningTask, at: datetime) -> None:
        if t.fail:
            self.not_before[("sync", t.key)] = at + BACKOFF
            return
        s = t.pull_snap
        if s is not None and not any(x.time == s.time for x in self.snaps.get(t.key, ())):
            # The manifest is copied with its verify state (and where it was set), not the protection.
            self.snaps.setdefault(t.key, []).append(replace(s, protected=False))
            self.snaps[t.key].sort(key=lambda x: x.time)
        self.last_sync[t.key] = at

    def _verify_done(self, t: RunningTask, at: datetime, *, complete: bool) -> None:
        """Snapshots are verified one after another; those finished stay verified."""
        if t.fail:
            self.not_before[("verify", t.key)] = at + BACKOFF
            return
        elapsed = (at - t.started).total_seconds()
        done = len(t.verify_scope) if complete else int(elapsed // max(1, t.verify_snap_s))
        marks = {
            s_time: min(t.started + timedelta(seconds=(i + 1) * t.verify_snap_s), at)
            for i, s_time in enumerate(t.verify_scope[:done])
        }
        bad = set()
        for s_time, mark in marks.items():
            if self.corrupted.get((t.key, s_time)):
                self.corrupted[(t.key, s_time)] -= 1
                bad.add(s_time)
            self.verify_attempts.append((mark, t.key, s_time, s_time not in bad))
        self.snaps[t.key] = [
            (
                replace(s, verified=None, verified_on=None, failed_at=marks[s.time])
                if s.time in bad
                else replace(s, verified=marks[s.time], verified_on=t.ds[0], failed_at=None)
            )
            if s.time in marks
            else s
            for s in self.snaps.get(t.key, ())
        ]
        if bad:  # the task ends with an error: the observer backs the group off as after any failed verify
            self.not_before[("verify", t.key)] = at + BACKOFF
        elif complete:
            self.verify_est[t.key] = int(elapsed)

    def _finish_gc(self, t: RunningTask, at: datetime) -> None:
        self.datastores[t.ds].last_gc_end = at

    def _finish_restore(self, t: RunningTask, at: datetime) -> None:
        """A (foreign) restore or restore test leaves nothing on the datastore."""

    # --- events ---

    def at(self, when: datetime, event: Callable[[World], None]) -> None:
        """Schedule an event; `run` fires it before the first cycle at or after `when`."""
        self._events.append((when, len(self._events), event))
        self._events.sort(key=lambda e: (e[0], e[1]))

    def fail_next(self, kind: str, vmid: int, times: int = 1) -> None:
        """The next `times` tasks of `kind` (backup, sync, verify) Backup Sentinel starts for the guest fail."""
        self._fail[(kind, vmid)] = self._fail.get((kind, vmid), 0) + times

    def node_offline(self, name: str, cluster_id: int = 1) -> None:
        """The node goes down: a backup running there dies (no snapshot, QEMU and its bitmap gone)."""
        self.nodes[(cluster_id, name)].online = False
        for t in [t for t in self.tasks if t.kind == "backup" and t.node == name and t.cluster_id == cluster_id]:
            g = self._guest_by(cluster_id, "target", t.key)
            if g is not None:
                g.bitmap_intact = False
            self._end(t, self.now, aborted_by="node_offline")

    def node_online(self, name: str, cluster_id: int = 1) -> None:
        self.nodes[(cluster_id, name)].online = True

    def migrate(self, vmid: int, node: str, cluster_id: int = 1) -> None:
        """Live migration: the dirty bitmap survives."""
        self.guest(vmid, cluster_id).node = node

    def restart_guest(self, vmid: int, cluster_id: int = 1) -> None:
        """Guest stop/start: the dirty bitmap is lost."""
        self.guest(vmid, cluster_id).bitmap_intact = False

    def foreign_task(
        self,
        kind: str,
        ds: DsKey,
        seconds: int,
        *,
        vmid: int | None = None,
        node: str = "",
        ns: str = "",
        cluster_id: int | None = None,
        src: DsKey | None = None,
    ) -> RunningTask:
        """A task Backup Sentinel did not start (emergency job, manual, other cluster):
        backup, sync, verify, gc or restore. A foreign backup leaves its
        snapshot like ours does, a foreign sync its copy."""
        if kind not in ("backup", "sync", "verify", "gc", "restore"):
            raise ValueError(f"no foreign {kind} task (prune is synchronous)")
        t = RunningTask(
            kind=kind,
            ds=ds,
            ns=ns,
            group=f"vm/{vmid}" if vmid is not None else "",
            node=node,
            src=src,
            started=self.now,
            ends=self.now + timedelta(seconds=seconds),
            ours=False,
            cluster_id=cluster_id,
            upid=self._upid(kind),
            vmid=vmid,
        )
        if kind == "backup" and vmid is not None:
            g = self._guest_by(cluster_id, "target", t.key)
            t.encrypted = g.encrypted if g else True
        if kind == "sync" and vmid is not None:
            g = self._guest_by(cluster_id, "offsite", t.key)
            source = [s for s in self.snaps.get(g.target, ()) if s.encrypted and s.ended is not None] if g else []
            t.pull_snap = max(source, key=lambda s: s.time) if source else None
        self.tasks.append(t)
        return t

    def _close(self, kinds: tuple[str, ...], target: object) -> None:
        for h in self.holds:
            if h.kind in kinds and h.target == target and (h.end is None or h.end > self.now):
                h.end = self.now

    def _hold(self, kind: str, target: object, until: datetime | None) -> None:
        self._close((kind,), target)
        self.holds.append(Hold(kind, target, self.now, until))

    def held(self, kind: str, target: object, at: datetime) -> bool:
        return any(h.kind == kind and h.target == target and h.holds(at) for h in self.holds)

    def pbs_maintenance_on(self, host: str, hours: float = 2) -> None:
        self.pbs_maintenance[host] = self.now + timedelta(hours=hours)
        self._hold("pbs", host, self.pbs_maintenance[host])

    def pbs_maintenance_off(self, host: str) -> None:
        self.pbs_maintenance.pop(host, None)
        self._close(("pbs",), host)

    def node_maintenance(self, name: str, hours: float | None = 2, cluster_id: int = 1) -> None:
        """`hours` None ends it."""
        n = self.nodes[(cluster_id, name)]
        n.maintenance_until = None if hours is None else self.now + timedelta(hours=hours)
        if hours is None:
            self._close(("node",), (cluster_id, name))
        else:
            self._hold("node", (cluster_id, name), n.maintenance_until)

    def pause(self, hours: float, cluster_id: int | None = None) -> None:
        until = self.now + timedelta(hours=hours)
        if cluster_id is None:
            self.global_pause_until = until
        else:
            self.clusters[cluster_id].pause_until = until
        self._hold("pause", cluster_id, until)

    def stop(self, cluster_id: int | None = None) -> None:
        """What the executor does on stop: start nothing, abort what Backup Sentinel
        started (per cluster: its backups and pulls; globally also verifies; never a GC)."""
        if cluster_id is None:
            self.global_stopped = True
            kinds = ("backup", "sync", "verify")
        else:
            self.clusters[cluster_id].stopped = True
            kinds = ("backup", "sync")
        self._hold("stop", cluster_id, None)
        for t in list(self.tasks):
            if t.ours and t.kind in kinds and (cluster_id is None or t.cluster_id == cluster_id):
                self._end(t, self.now, aborted_by="stop")

    def continue_(self, cluster_id: int | None = None) -> None:
        if cluster_id is None:
            self.global_stopped = False
            self.global_pause_until = None
        else:
            self.clusters[cluster_id].stopped = False
            self.clusters[cluster_id].pause_until = None
        self._close(("pause", "stop"), cluster_id)

    def verify_externally(self, key: GroupKey) -> None:
        """Someone else's verify job on the group's own PBS verified it just now."""
        self.snaps[key] = [replace(s, verified=self.now, verified_on=key[0]) for s in self.snaps.get(key, ())]

    # --- the loop ---

    def _fire_events(self) -> None:
        while self._events and self._events[0][0] <= self.now:
            _, _, event = self._events.pop(0)
            event(self)

    def _reborn(self) -> World:
        """A world rebuilt from nothing but the facts (a restarted Backup Sentinel
        observing the same machines): no log, history or pending events, and
        no object shared with the running world."""
        events, history, log = self._events, self.history, self.log
        self._events, self.history, self.log = [], [], []
        try:
            return copy.deepcopy(self)
        finally:
            self._events, self.history, self.log = events, history, log

    def run(
        self,
        until: datetime,
        step_s: int = 60,
        restart_every: int | None = None,
        on_restart: Callable[[], Callable[[State], list[Action]]] | None = None,
    ) -> list[tuple[datetime, Action]]:
        """state -> plan -> apply -> advance(step) until `until`; returns this run's log.

        With `restart_every=n`, every n-th cycle is a restart: the state comes
        from a world rebuilt from the facts alone, and `on_restart()` (if given)
        returns the plan function to use from then on (a test reloads the
        planner module there). In that mode every state is also planned twice
        and both answers must be equal."""
        self.step_s = step_s
        if self.run_started is None:
            self.run_started = self.now
        first = len(self.log)
        plan_fn: Callable[[State], list[Action]] = planner.plan
        cycle = 0
        while self.now < until:
            self._fire_events()
            restart = bool(restart_every) and cycle % restart_every == 0
            if restart and on_restart is not None:
                plan_fn = on_restart()
            observed = self._reborn().state() if restart else self.state()
            actions = plan_fn(observed)
            if restart_every and plan_fn(observed) != actions:
                raise RuntimeError(f"the planner answered one state twice differently at {self.now}")
            self.apply(actions)
            self.advance(step_s)
            cycle += 1
        return self.log[first:]

    def intervals(self) -> list[Interval]:
        """Every task's interval so far, the running ones open-ended."""
        running = [
            Interval(
                kind=t.kind,
                ds=t.ds,
                node=t.node,
                group=t.key,
                src=t.src,
                start=t.started,
                end=None,
                ours=t.ours,
                cluster_id=t.cluster_id,
                route_id=t.route_id,
            )
            for t in self.tasks
        ]
        return self.history + running
