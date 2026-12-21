"""What the conductor's planner sees and decides (pure data, no I/O).

The observer builds a complete `State` every cycle; `planner.plan(state)`
returns the `Action`s to take now. All datetimes are timezone-aware UTC.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime

from app.services.conductor.maintenance import Span
from app.services.conductor.settings import GuestPlan

DsKey = tuple[str, str]  # (pbs_host, store)
GroupKey = tuple[str, str, str, str]  # (pbs_host, store, ns, "vm/100")
NsKey = tuple[str, str, str]  # (pbs_host, store, ns)


@dataclass(frozen=True, slots=True)
class Task:
    """A task running on a PBS or PVE node, started by us or anyone else.

    Observer contract: a vzdump task seen on a PVE node always carries its
    `cluster_id` and `node`; a task seen only on a PBS carries `node=""` (it
    then occupies a datastore slot but no node). A backup task with a node name
    and `cluster_id None` blocks that node name in every cluster.
    `ours` is required so that a foreign task is never taken for Backup Sentinel's.
    """

    kind: str  # backup | sync | verify | gc | prune | restore
    ds: DsKey
    ns: str
    group: str
    node: str  # PVE node; "" unless backup
    src: DsKey | None  # sync source
    started: datetime
    ours: bool
    cluster_id: int | None = None
    upid: str = ""
    # --- stage 4: offsite ---
    # A sync JOB run (`syncjob`): the job's id, read from the task row's worker id (never from the UPID).
    job_id: str = ""
    # --- end stage 4 ---


@dataclass(frozen=True, slots=True)
class Snap:
    """One snapshot of a group as listed on its datastore.

    `ended` None means IN PROGRESS and nothing else: PBS lists the unfinished
    snapshot of a running backup (or a stale one a dead backup left behind);
    the planner ignores it entirely. The observer reports a finished snapshot
    whose end it does not know as `ended = time`. `verified` means verified ON THIS
    datastore: the observer reports only a verification whose verify task ran
    on this snapshot's PBS. A pull copies the source manifest's verify state,
    so an offsite copy carries the source's mark although it was never
    verified there; that mark is not reported (provenance, not a heuristic).
    """

    time: datetime
    # None = still being written (in progress); a finished snapshot always has
    # an end (its own time when nothing better is known).
    ended: datetime | None
    verified: datetime | None
    encrypted: bool
    # When its last verification ON THIS datastore failed (None: no failure
    # known). The observer reports `verified` None for such a snapshot.
    verify_failed_at: datetime | None = None
    # PBS's `protected` flag (never pruned). None = unknown (a listing stored
    # before the flag was read, or an own protect/unprotect of unknown outcome
    # the next listing has not shown yet): nothing is decided on an unknown flag.
    protected: bool | None = False
    size: int | None = None  # bytes as PBS lists the snapshot (None: not listed with one)


@dataclass(frozen=True, slots=True)
class Guest:
    cluster_id: int
    vmid: int
    group: str  # "vm/100"
    node: str
    plan: GuestPlan
    target: GroupKey | None  # None: no usable target (plan.problem says why)
    offsite: GroupKey | None
    route_id: int | None
    est_incremental_s: int
    est_full_s: int
    bitmap_intact: bool
    attempts: int  # failures in the current backup day
    needs_attention: bool
    # v3.43.11: no longer in PVE (`db_clusters.gone_sql`: missing at the last PVE sync, not merely on an offline
    # node). Never due, never started; its groups stay observed (retention, verify, copies).
    gone: bool = False
    # Stage 3 (D1): the latest slot of the hourly cadence at or before now while now lies in the cluster's daytime
    # window (`cadence.hourly_slot`); None outside it and for a guest that is not hourly.
    hourly_slot: datetime | None = None


@dataclass(frozen=True, slots=True)
class BackupRequest:
    """An open backup on request ("Jetzt sichern", `db_backup_requests`): one backup of the guest, before every
    other due backup. `run` "now": the night window does not hold it; "night": it starts inside the night
    window only. It counts from `not_before` until `expires_at` (exclusive)."""

    id: int
    cluster_id: int
    vmid: int
    run: str  # now | night
    requested_at: datetime
    not_before: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class RequestProtection:
    """The protection of the snapshot a request's backup made: it lasts `until`; `own` once Backup Sentinel's
    protect succeeded (only such a protection is removed again); `release_now`: the operator ended it early."""

    request_id: int
    until: datetime
    own: bool
    release_now: bool = False
    # until when the group's prune waits for a protect that has not succeeded (None: until `until`): a protect
    # that can never succeed must not hold the prune for the whole time asked
    hold_until: datetime | None = None


@dataclass(frozen=True, slots=True)
class Copy:
    """A guest's backup group and where a route copies it (any cluster, whatever its switch: the offsite
    datastore's switch decides what Backup Sentinel does with the copy). From the database, not from PVE."""

    cluster_id: int
    vmid: int
    target: GroupKey
    offsite: GroupKey


@dataclass(frozen=True, slots=True)
class Datastore:
    key: DsKey
    mode: str  # off | dry_run | active (prune/GC/verify by Backup Sentinel)
    slow: bool
    gc_interval_days: int
    verify_recheck_days: int
    last_gc_end: datetime | None
    known: bool  # reachable and observed this cycle
    # Namespaces of this datastore a sync writes into (the observer's one
    # definition, `observer.pull_namespaces`). There a snapshot's verification
    # may be the source's, so a verify must not rely on PBS's ignore-verified.
    pull_namespaces: frozenset[str] = frozenset()
    # A group is verified again this many days after its last verification on this datastore (one task then
    # takes every snapshot written since: PBS reads a chunk once per task). 0: no cadence, every open
    # snapshot at once.
    verify_every_days: int = 0
    # Read threads of a verify here (PBS `read-threads`, 1-32). None: one on a slow datastore, else whatever
    # the PBS is set to.
    verify_read_threads: int | None = None
    # Whether the PBS takes `read-threads` at all (4.1 on, `pbs_release`); an older one refuses the parameter.
    read_threads_known: bool = True
    # A GC an admin asked for ahead of the interval (`gc_request`): when, while the request is open. It makes
    # the GC due at once; every other rule stays.
    gc_requested_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Cluster:
    id: int
    mode: str  # off | dry_run | active
    day_start: datetime  # start of the current backup day (UTC)
    week_start: datetime  # start of the current backup week (UTC)
    pause_until: datetime | None
    stopped: bool
    # Stage 3: the end of the current backup day's night window (start_time .. night_end, UTC). From then until
    # the next start_time no new backup starts. None: no window (always open).
    night_end: datetime | None = None
    # The cluster's maintenance windows around now (`maintenance.merged`: overlapping ones as one span), from a
    # day or two back to two days ahead: no backup and no pull of its guests starts while one holds at
    # `State.now` - so a plan for a later `now` (the simulator, a dry run) respects the upcoming ones too.
    maintenance: tuple[Span, ...] = ()


@dataclass(frozen=True, slots=True)
class Node:
    cluster_id: int
    name: str
    online: bool
    maintenance_until: datetime | None
    # Stage 3: nothing new starts on the node before this (an emergency job's run just ended there: its guests'
    # snapshots are listed only after the next sync).
    settle_until: datetime | None = None


@dataclass(frozen=True, slots=True)
class Route:
    id: int
    src: tuple[str, str, str]  # (pbs_host, store, ns)
    dst: tuple[str, str, str]
    window_open: bool
    window_end: datetime | None  # None with window_open: open, end unknown
    cycle_start: datetime
    longest_window_s: int | None = None  # longest window of the route; None = unknown
    # --- stage 4: offsite ---
    # The route's own switch: off | dry_run | active. The observer always sets the stored one; the default
    # keeps the pure tests and the simulator in stage-1 behaviour (pulls planned as a dry run).
    mode: str = "dry_run"
    # --- end stage 4 ---
    # While the window is closed: when it opens next (UTC); None = open now, or unknown.
    next_open: datetime | None = None
    # The stretches the route's windows are open from now on (`settings.open_spans`): a pull runs only in them,
    # so its expected end counts the remaining time there. Empty: not known (the end is counted straight on).
    open_spans: tuple[tuple[datetime, datetime], ...] = ()


@dataclass(frozen=True, slots=True)
class State:
    now: datetime
    clusters: tuple[Cluster, ...] = ()
    nodes: tuple[Node, ...] = ()
    guests: tuple[Guest, ...] = ()
    datastores: tuple[Datastore, ...] = ()
    snaps: Mapping[GroupKey, tuple[Snap, ...]] = field(default_factory=dict)
    last_prune: Mapping[GroupKey, datetime] = field(default_factory=dict)
    routes: tuple[Route, ...] = ()
    tasks: tuple[Task, ...] = ()
    pbs_maintenance: Mapping[str, datetime] = field(default_factory=dict)  # pbs_host -> until
    pulls_per_direction: Mapping[str, int] = field(default_factory=dict)  # pbs_host -> limit
    # target pbs_host -> pulls at once from ONE source PBS into it (missing: no limit beside the one per PBS)
    pulls_per_link: Mapping[str, int] = field(default_factory=dict)
    sync_est_s: Mapping[GroupKey, int] = field(default_factory=dict)  # offsite group -> seconds
    # --- estimates by size (`estimates`) ---
    line_mbit: Mapping[str, int] = field(default_factory=dict)  # pbs_host -> its line (up and down alike)
    verify_rate: Mapping[DsKey, float] = field(default_factory=dict)  # datastore -> seconds per byte verified
    verify_est_bytes: Mapping[GroupKey, int] = field(default_factory=dict)  # what `verify_est_s` assumed
    # offsite group -> (bytes, bit/s) a FIRST pull's estimate assumed (a group pulled before: its last duration)
    sync_est_basis: Mapping[GroupKey, tuple[int, int]] = field(default_factory=dict)
    pull_factor: Mapping[DsKey, float] = field(default_factory=dict)  # target datastore -> `estimates.pull_factors`
    # offsite group -> seconds its pulls aborted at the window end ran since the last completed one: done already
    pull_run_s: Mapping[GroupKey, int] = field(default_factory=dict)
    global_pause_until: datetime | None = None
    global_stopped: bool = False
    # offsite group -> end of its last successful pull. "Pulled this cycle"
    # cannot be read from the snapshot: the copy is usually older than the cycle.
    last_sync: Mapping[GroupKey, datetime] = field(default_factory=dict)
    # Back-off contract: (kind, group key) -> do not start before. kind is
    # "sync" (key = the OFFSITE group), "verify" or "prune". The observer writes
    # it after a failure with a growing delay; the planner skips such a
    # candidate while the entry lies in the future (an entry <= now has no
    # effect), so the next candidate takes the line or slot. "gc" uses the key
    # (pbs_host, store, "", "").
    not_before: Mapping[tuple[str, GroupKey], datetime] = field(default_factory=dict)
    # group -> its resolved retention (keep-* -> count), from the settings
    # chain (`settings.resolve_retention`). A group without one is not pruned.
    retention: Mapping[GroupKey, Mapping[str, int]] = field(default_factory=dict)
    # (offsite group, snapshot time) whose protection Backup Sentinel set itself -> the
    # source namespace it was set for (stored with the own task, provenance):
    # its latest successful own protect/unprotect of that snapshot is a protect.
    # Only such a protection is ever removed again (a human's never), and only
    # while the guest still backs up into exactly that source.
    own_protected: Mapping[tuple[GroupKey, datetime], NsKey] = field(default_factory=dict)
    # (offsite group, snapshot time) whose latest own protect/unprotect is a
    # protect of unknown outcome (no answer) after no successful one.
    own_unknown: frozenset[tuple[GroupKey, datetime]] = frozenset()
    # Every guest's group with an offsite copy (see `Copy`); the protection duty works on these.
    copies: tuple[Copy, ...] = ()
    # Groups of an own backup still open in conductor_tasks that occupies nothing more (stage 3): the planner
    # starts no backup of that guest (the executor's `own_open` is the guard); node and slots are free.
    open_backup_groups: frozenset[GroupKey] = frozenset()
    # L6: datastore -> when an own verify there was last aborted for a backup (`aborted: backup_due`; its end, else
    # its start): on a slow datastore no new verify starts for the rest of that night while a guest is still due.
    verify_aborted_for_backup: Mapping[DsKey, datetime] = field(default_factory=dict)
    # Groups whose last own verify failed and that have not changed since (no new or removed snapshot, no
    # verification after it): no verify of them is started (`observer.failed_verify_unchanged`).
    verify_unchanged: frozenset[GroupKey] = frozenset()
    # Groups whose latest ended verify did not end OK (aborted - a PBS shutdown, an abort for a backup - or
    # failed): PBS marks every snapshot it got through as verified, so the cadence would count from that cut
    # run and leave the rest of the group open for days. Their turn holds until a verify of them ends OK
    # (`observer.verify_cut`, `planner._verify_turn`).
    verify_cut: frozenset[GroupKey] = frozenset()
    # Stage 5: the queued restore tests the observer knows (queue order); the
    # planner judges each one (`planner.restore_verdicts`) and emits no action.
    restore_queue: tuple[RestoreWant, ...] = ()
    # group -> seconds its last successful verify took (the observer's `verify_est`, from the task history with
    # Backup Sentinel's own tasks merged in): how long a verify of it would run (`planner.verify_wait`).
    verify_est_s: Mapping[GroupKey, int] = field(default_factory=dict)
    # datastore -> start of the latest verify there (any group, whoever started it; from the task history with
    # Backup Sentinel's own tasks merged in): whether the backup day's first verify has started (`planner._verify_order`).
    last_verify_start: Mapping[DsKey, datetime] = field(default_factory=dict)
    # Interrupted pulls: offsite group -> when the current streak of own pulls aborted at the window end began
    # (the first abort's end, else its start). Only while the group's LATEST own pull is such an abort and none
    # completed since (`offsite_observe.interrupted`): PBS keeps the chunks already pulled, the next pull skips
    # them - so these go first, and the destination's GC (and a long verify on a slow one) waits for them.
    interrupted_pulls: Mapping[GroupKey, datetime] = field(default_factory=dict)
    # Backups on request: the open requests (oldest first), ...
    backup_requests: tuple[BackupRequest, ...] = ()
    # ... (target group, snapshot time) of a done request -> its protection while that is not over, ...
    request_protect: Mapping[tuple[GroupKey, datetime], RequestProtection] = field(default_factory=dict)
    # ... and the groups of a request that ended OK whose snapshot is not identified yet (not pruned meanwhile).
    request_pending_groups: frozenset[GroupKey] = frozenset()


@dataclass(frozen=True, slots=True)
class Action:
    kind: str  # start_backup | start_sync | start_verify | start_gc | prune | protect | unprotect | abort
    ds: DsKey | None
    ns: str = ""
    group: str = ""
    node: str = ""
    cluster_id: int | None = None
    route_id: int | None = None
    upid: str = ""  # for abort
    reason: str = ""  # i18n key suffix, e.g. "due_daily"
    src: DsKey | None = None  # start_sync: the datastore pulled from; protect/unprotect: the source's
    src_ns: str = ""  # protect / unprotect: the source namespace (provenance); start_sync: the one pulled from
    # start_verify: the snapshot times to verify (empty: the whole group);
    # protect / unprotect: the one snapshot whose flag is set. For a verify:
    # whether PBS may skip what carries a verification (`ignore-verified`),
    # re-verify after that many days (`outdated-after`) and read threads
    # (None: PBS's default).
    snapshots: tuple[datetime, ...] = ()
    ignore_verified: bool = True
    outdated_after_days: int | None = None
    read_threads: int | None = None
    # prune: the retention to prune with (keep-* -> count). Left out of the
    # hash (a mapping is not hashable); equality still compares it.
    keep: Mapping[str, int] | None = field(default=None, hash=False)


# --- restore tests (stage 5) ---


@dataclass(frozen=True, slots=True)
class RestoreWant:
    """A queued restore test. `group` is its SOURCE group (where it reads from)."""

    run_id: int
    group: GroupKey
    cluster_id: int | None
    queued_at: datetime
    scheduled: bool  # trigger "scheduled"; a manual run is never held


@dataclass(frozen=True, slots=True)
class RestoreVerdict:
    """The planner's word on one queued restore test. `mode` is its source datastore's switch (`off` when
    the datastore is not in the state); `hold` = it waits, the datastore is active and the run scheduled."""

    run_id: int
    group: GroupKey
    start: bool
    reason: str
    mode: str
    hold: bool
