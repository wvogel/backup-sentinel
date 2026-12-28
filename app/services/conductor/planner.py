"""The conductor's planner: `plan(state) -> list[Action]` (pure).

Level-triggered: it gets the complete observed state every cycle and returns
what to start now; it keeps no memory between calls, reads no clock (time is
`state.now`) and does no I/O. The same state always yields the same actions.

Rules (spec "Backups", "Prune", "Offsite sync", "Verify", "Garbage
collection", "Resources and limits", "Priorities") are composed in `plan()` in
this order: backups, abort
of pulls whose window closed, sync, verify, prune, GC. Each step sees what runs
and what this plan already chose through one `_Occupancy`. An aborted task
keeps its line/slot for the rest of the plan (deliberate: what it frees is used
one cycle later, when the observer no longer sees it running).

A due GC outranks starting a new verify only while the datastore is otherwise
free for it (nothing heavy running or chosen): then no new verify starts and
the GC takes the next idle cycle. While other heavy work blocks the GC anyway,
a fast datastore keeps verifying, so neither starves.

A group being written (a backup into it, or a pull into it, running or
chosen) is not verified. A snapshot with `ended None` is in progress and
counts for nothing: not as a backup of the day, not for verify, prune or a pull.

Back-off: a sync, verify, prune or GC candidate whose `State.not_before` entry
lies in the future is skipped, so a failing task does not block the line or
slot.

A verify waits for a write of its group that is about to come (`verify_wait`), so one task covers the old and
the new snapshot (PBS reads a chunk once per task): the guest's own backup on a backup namespace, the route's
pull on an offsite namespace (a source snapshot not pulled yet, or the source's backup of tonight: backup ->
pull). Only when the write would fall inside the verify's expected run (its last successful duration,
`State.verify_est_s`, else VERIFY_DEFAULT_S, plus VERIFY_WAIT_MARGIN, at most VERIFY_WAIT_LEAD_MAX) or is
pending right now, and only when it is really coming: not for an hourly guest, a guest gone, excluded or
needing attention, a node offline or in maintenance, a backup or pull in its failure back-off, a cluster or
route not conducted (mode active or dry run), paused, stopped or in maintenance (now or when the night
starts). A pending write holds at most VERIFY_WAIT_MAX: from the start of the backup day for a backup, from the
end of the source snapshot for a pull; after that the verify runs anyway.

A group whose last own verify failed is not verified again until it changed (a
new or removed snapshot, a verification after it: `State.verify_unchanged`, the
observer derives it from the database) - a verify that fails deterministically
(a snapshot directory without a manifest) is not repeated every back-off.

A snapshot whose verification failed (`Snap.verify_failed_at`) is not open for
VERIFY_FAILED_RETRY_DAYS: it causes no verify by itself and does not hold the
group's other snapshots back. Afterwards it is verified again with PBS's filter
off (PBS counts a failed state as "verified" under it).

What the executor needs travels in the action: a verify names its snapshots
(or none: the whole group), whether PBS's `ignore-verified` filter may be used
(never on a namespace a sync writes into: PBS applies it at every scope and the
pulled manifest carries the source's verification), `outdated-after` and the
read threads; a prune carries its resolved retention (`State.retention`) — a
group without one is not pruned, no default is invented here.

Protection follows the source (spec "Protected snapshots"): a duty of the
OFFSITE datastore's switch. A finished copy whose source snapshot (same guest,
same backup time) is protected gets `protect`; a copy Backup Sentinel protected itself
(`State.own_protected`) whose source snapshot still exists, is known
unprotected and whose source datastore is readable gets `unprotect`. A flag
that is unknown (`Snap.protected None`) decides nothing. These are metadata
writes: no task kind, never heavy, never blocked by GC/verify/sync, never
aborted, at most MAX_PROTECTS_PER_DATASTORE per datastore (oldest first). A
protected source snapshot without any copy is only reported
(`protected_without_copy`): a pull cannot fetch one chosen older snapshot.
It works on `State.copies` (every cluster, whatever its switch); an offsite
group fed from different source groups is left alone (`ambiguous_offsite`).
An unprotect needs the provenance: the protection was set for exactly the
guest's current source namespace (`State.own_protected`).

Restore tests (stage 5): every queued restore test (`State.restore_queue`) is
judged between syncs and verifies (`restore_verdicts`): backup > sync >
restore test > verify > GC, with one exception against starvation — a GC that
is due on an otherwise idle datastore goes first ("a due GC outranks a new
verify"). The first startable one occupies its source datastore as a heavy
`restore` task for the rest of the plan (single-slot queue). The section emits
no action: the restore queue starts the run itself and only asks the planner
(`restore_gate`). The planner never aborts a restore test, nor anything for one.

Aborts are emitted only for tasks Backup Sentinel started (`ours`): a sync whose route
window closed (or whose guest's route no longer exists). Never for a backup, verify, GC, prune or restore, and
never because of a pause or stop (that is the executor's business). A verify is not aborted for a backup: beside a
running verify a slow datastore takes one backup writer instead of two (`backup_slots`).

Interrupted pulls (`State.interrupted_pulls`: the group's latest own pull was aborted at the window end, none
completed since): PBS keeps the chunks already fetched and the next pull skips them, so progress accumulates -
unless something gets in the way. Such a pull goes first in its window (the one waiting longest first) and
takes the whole window (no fit check); while one into a datastore is still due, that datastore's GC is not due
(a GC would delete the fetched chunks) for at most GC_HOLD_FOR_PULL_DAYS from the streak's first abort; and on a
slow destination no verify starts that would still run when the pull's next window opens (an unknown estimate:
none), within the same days. A running verify is never aborted for it. `pull_waits` names these holds.

A pull that was begun is finished with THE SAME snapshot (`pinned`): PBS's sync job cannot be told which snapshot to
copy - with `transfer-last=1` and `verified-only` it takes the newest verified one, and a snapshot it has not copied
before it fetches whole (it skips only the volumes of the very snapshot that are complete at the target). So while
the unfinished snapshot of a pull lies at the target and its source snapshot is the newest verified one there, the
SOURCE group is not verified (a verify would mark a newer snapshot, the next pull would begin that one from its
first volume: seen live 2026-12-08, a 10 TiB guest began anew after two nights) and neither the source group nor
the target group is pruned, whatever their retention says (the snapshot and what was fetched of it must stay) -
for at most PIN_DAYS from the snapshot's time, on a route that pulls.

Verify cadence: a group is verified every `Datastore.verify_every_days` days (one task for the snapshots written
since), planned anew every cycle - the longest group first after the night's backups, then only what is expected
to end before the next backup day starts (`_verify_order`).

Backups on request (`State.backup_requests`, "Jetzt sichern"): the guest of an open request that counts now
(`requested`: from `not_before` until `expires_at`) is a backup candidate whatever its snapshots say, and goes
before every other due backup (operator decision 2026-12-16), the oldest request first. Every switch and every
resource holds it like any backup (stop, pause, maintenance, node busy, datastore slots); what does not: the
night window for a request of run `now`, the back-off after a failure and the attention mark. Nothing running is
aborted for it. `request_holds` names why a request does not start with this plan. The snapshot a request's
backup made (`State.request_protect`) is protected on its own datastore until its time is over and unprotected
then - a duty of that datastore's switch; only a protection Backup Sentinel set itself is removed, an unknown
flag decides nothing. The protect is planned as soon as the request knows its snapshot, before the listing
shows it. Its group is not pruned between the backup's end and the protect. The copy of such a
snapshot follows by the rule below (protection follows the source); one without a copy is not reported.

Maintenance windows (`Cluster.maintenance`): while one of a cluster's windows holds at `state.now`, the cluster
is held exactly like a paused one - no backup of its guests (hourly ones included) and no pull of their
offsite groups starts, nothing is aborted, its datastores' duties go on. The gate reads `state.now`, so a plan
for a later moment (the simulator's nights) plans nothing inside an upcoming window; once it is over, due
guests start again while the night window is open, otherwise in the next night (the planner's usual rules).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

from app.services.conductor import maintenance
from app.services.conductor.maintenance import Span
from app.services.conductor.model import (
    Action,
    BackupRequest,
    Cluster,
    Copy,
    Datastore,
    DsKey,
    GroupKey,
    Guest,
    Node,
    RestoreVerdict,
    RestoreWant,
    Route,
    Snap,
    State,
    Task,
)

# A guest without a usable duration estimate (no vzdump history) sorts as if it
# took a whole day: "no history -> treat as long", and it must not jump ahead
# of guests known to be long.
UNKNOWN_ESTIMATE_S = 24 * 3600

MAX_PRUNES_PER_DATASTORE = 20
MAX_PROTECTS_PER_DATASTORE = 20  # protect + unprotect per datastore per plan
# A request's snapshot the listing does not show yet is protected this long after its backup (see
# `_request_protection_wanted`); after that only a listed one is.
PROTECT_UNLISTED_FOR = timedelta(hours=6)
# A snapshot whose verification failed is not verified again before this many days.
VERIFY_FAILED_RETRY_DAYS = 7

_ACTIVE_MODES = ("active", "dry_run")  # the dry run plans exactly like active
# What makes a datastore busy ("heavy"): a sync counts on its source and target.
_HEAVY = ("backup", "sync", "verify", "gc", "restore")
# Planned action kind -> the task kind it starts.
_TASK_KIND = {
    "start_backup": "backup",
    "start_sync": "sync",
    "start_verify": "verify",
    "start_gc": "gc",
    "prune": "prune",
}
_NEVER = datetime.min.replace(tzinfo=UTC)


def backup_slots(ds: Datastore, verifying: bool = False) -> int:
    """Concurrent backup writers a datastore takes: 2, a slow one too (operator decision 2026-11-29: incremental
    backups write little) - but 1 on a slow datastore while a verify runs there (operator decision 2026-12-03:
    a verify is never aborted for a backup; beside it one writer at a time)."""
    return 1 if ds.slow and verifying else 2


def expected_backup_s(g: Guest) -> int:
    estimate = g.est_incremental_s if g.bitmap_intact else g.est_full_s
    return estimate if estimate and estimate > 0 else UNKNOWN_ESTIMATE_S


def finished(snaps: Iterable[Snap] | None) -> tuple[Snap, ...]:
    """The finished snapshots. `ended None` means in progress (model.Snap): it
    counts for nothing - not as a backup, not for verify, prune or a pull."""
    return tuple(s for s in snaps or () if s.ended is not None)


def night_due(g: Guest, snaps: Iterable[Snap] | None, cluster: Cluster) -> bool:
    """Due by the night's rule. Daily: no backup that ended within the current backup day. Weekly: none
    that ended within the current backup week. Hourly (D2): as daily while the guest keeps its nightly backup
    (`plan.hourly_nightly`), never otherwise. A running backup of the group (see `_Occupancy`), not its
    unfinished snapshot, keeps it from starting twice."""
    if g.plan.cadence == "hourly" and not g.plan.hourly_nightly:
        return False
    since = cluster.week_start if g.plan.cadence == "weekly" else cluster.day_start
    return not any(s.ended >= since for s in finished(snaps))


def hourly_due(g: Guest, snaps: Iterable[Snap] | None) -> bool:
    """Due by its daytime slot (D1): an hourly guest while now lies in its cluster's window (`hourly_slot`) and no
    backup of it ended at or after the latest slot. Missed slots coalesce: the latest slot counts, none is caught
    up later."""
    if g.plan.cadence != "hourly" or g.hourly_slot is None:
        return False
    return not any(s.ended >= g.hourly_slot for s in finished(snaps))


def is_due(g: Guest, snaps: Iterable[Snap] | None, cluster: Cluster) -> bool:
    """Due by its slot (hourly guests, inside the daytime window) or by the night's rule (`night_due`)."""
    return hourly_due(g, snaps) or night_due(g, snaps, cluster)


def _last_backup(snaps: Iterable[Snap] | None) -> datetime:
    return max((s.ended for s in finished(snaps)), default=_NEVER)


def in_night(cluster: Cluster, now: datetime) -> bool:
    """Whether new backups may start now: within the backup day's night window (start_time until night_end;
    a cluster without a window: always)."""
    return cluster.night_end is None or now < cluster.night_end


def _active(until: datetime | None, now: datetime) -> bool:
    """A pause/maintenance switch holds while its limit lies in the future."""
    return until is not None and until > now


@dataclass
class _Occupancy:
    """What runs now plus what this plan has chosen so far (one plan only).

    Running tasks of any owner and cluster count, so two clusters sharing a
    datastore share its limits."""

    kinds_on_ds: dict[DsKey, dict[str, int]] = field(default_factory=dict)
    groups: dict[str, set[GroupKey]] = field(default_factory=dict)  # task kind -> groups
    busy_nodes: set[tuple[int | None, str]] = field(default_factory=set)
    pulls_into: dict[str, int] = field(default_factory=dict)  # pbs_host -> syncs it pulls
    pulls_out_of: dict[str, int] = field(default_factory=dict)  # pbs_host -> syncs reading it
    pulls_on_link: dict[tuple[str, str], int] = field(default_factory=dict)  # (source host, target host) -> syncs
    chosen_on_ds: dict[DsKey, set[str]] = field(default_factory=dict)  # task kinds chosen in this plan

    @classmethod
    def observe(cls, state: State) -> _Occupancy:
        occ = cls()
        for t in state.tasks:
            occ._add(t.kind, t.ds, t.ns, t.group, src=t.src, node=t.node, cluster_id=t.cluster_id)
        return occ

    def _add(
        self,
        kind: str,
        ds: DsKey,
        ns: str,
        group: str,
        *,
        src: DsKey | None = None,
        node: str = "",
        cluster_id: int | None = None,
    ) -> None:
        # Counts cover every task on the datastore: any namespace, cluster, owner.
        self._count(ds, kind)
        if group:
            self.groups.setdefault(kind, set()).add((ds[0], ds[1], ns, group))
        if kind == "backup" and node:
            self.busy_nodes.add((cluster_id, node))
        if kind == "sync":
            self.pulls_into[ds[0]] = self.pulls_into.get(ds[0], 0) + 1
            if src is not None:
                self._count(src, kind)
                self.pulls_out_of[src[0]] = self.pulls_out_of.get(src[0], 0) + 1
                link = (src[0], ds[0])
                self.pulls_on_link[link] = self.pulls_on_link.get(link, 0) + 1

    def _count(self, ds: DsKey, kind: str) -> None:
        on_ds = self.kinds_on_ds.setdefault(ds, {})
        on_ds[kind] = on_ds.get(kind, 0) + 1

    def choose(self, action: Action) -> None:
        kind = _TASK_KIND.get(action.kind)
        if kind is not None and action.ds is not None:
            self.chosen_on_ds.setdefault(action.ds, set()).add(kind)
            self._add(
                kind,
                action.ds,
                action.ns,
                action.group,
                src=action.src,
                node=action.node,
                cluster_id=action.cluster_id,
            )

    def node_busy(self, cluster_id: int, node: str) -> bool:
        # A backup task whose cluster is unknown blocks every node of that name:
        # PVE runs one vzdump per node, and a wrong wait is cheaper than two.
        return (cluster_id, node) in self.busy_nodes or (None, node) in self.busy_nodes

    def count(self, ds: DsKey, kind: str) -> int:
        return self.kinds_on_ds.get(ds, {}).get(kind, 0)

    def ds_backups(self, ds: DsKey) -> int:
        return self.count(ds, "backup")

    def heavy(self, ds: DsKey) -> bool:
        return any(self.count(ds, kind) for kind in _HEAVY)

    def has_group(self, kind: str, key: GroupKey) -> bool:
        return key in self.groups.get(kind, ())

    def chosen(self, kind: str, ds: DsKey) -> bool:
        """Whether this plan already chose a task of `kind` (task kind) on `ds`."""
        return kind in self.chosen_on_ds.get(ds, ())


@dataclass
class _Ctx:
    state: State
    occ: _Occupancy
    clusters: dict[int, Cluster]
    nodes: dict[tuple[int, str], Node]
    datastores: dict[DsKey, Datastore]
    actions: list[Action] = field(default_factory=list)
    restore: list[RestoreVerdict] = field(default_factory=list)
    requests: dict[tuple[int, int], BackupRequest] = field(default_factory=dict)
    _emitted: set[Action] = field(default_factory=set)
    _writers: dict[GroupKey, list[Guest]] | None = None

    @classmethod
    def build(cls, state: State) -> _Ctx:
        return cls(
            state=state,
            occ=_Occupancy.observe(state),
            clusters={c.id: c for c in state.clusters},
            nodes={(n.cluster_id, n.name): n for n in state.nodes},
            datastores={d.key: d for d in state.datastores},
            requests=requested(state),
        )

    def emit(self, action: Action) -> None:
        if action in self._emitted:
            return
        self._emitted.add(action)
        self.actions.append(action)
        self.occ.choose(action)

    def writers(self) -> dict[GroupKey, list[Guest]]:
        """Group -> the guests whose backup (target) or pull (offsite) writes it."""
        if self._writers is None:
            self._writers = {}
            for g in self.state.guests:
                for key in {g.target, g.offsite} - {None}:
                    self._writers.setdefault(key, []).append(g)
        return self._writers

    def maintained(self) -> list[Datastore]:
        """Datastores whose duties (prune, GC, verify) Backup Sentinel may start now."""
        return [d for d in sorted(self.datastores.values(), key=lambda d: d.key) if _duties_allowed(self, d)]


def plan(state: State) -> list[Action]:
    return list(_run(state).actions)


def _run(state: State) -> _Ctx:
    ctx = _Ctx.build(state)
    _plan_backups(ctx)
    _abort_syncs_at_window_end(ctx)
    _plan_syncs(ctx)
    _plan_restore_tests(ctx)  # stage 5: judged only, no action
    _plan_verifies(ctx)  # a due GC outranks starting a new verify
    # Per datastore the order is backup -> sync -> (verify) -> prune -> GC: a
    # prune takes seconds, a due GC must not hold pending prunes for days. GC
    # then waits for the cycle after the prunes.
    _plan_prunes(ctx)
    _plan_gcs(ctx)
    _plan_protection(ctx)  # not a task: occupies nothing, so its place in the order changes nothing
    return ctx


def _held_back(ctx: _Ctx, kind: str, key: GroupKey) -> bool:
    """Back-off after failures (written by the observer): skip while in the future."""
    return _active(ctx.state.not_before.get((kind, key)), ctx.state.now)


def _globally_held(state: State) -> bool:
    return state.global_stopped or _active(state.global_pause_until, state.now)


def _pbs_held(ctx: _Ctx, pbs_host: str) -> bool:
    return _active(ctx.state.pbs_maintenance.get(pbs_host), ctx.state.now)


def in_maintenance(c: Cluster, now: datetime) -> Span | None:
    """The cluster's maintenance window that holds at `now` (overlapping ones as one), else None."""
    return maintenance.active(c.maintenance, now)


def _cluster_held(c: Cluster, now: datetime) -> bool:
    """The cluster's own switches and its maintenance window: stopped, paused, or in maintenance at `now`."""
    return c.stopped or _active(c.pause_until, now) or in_maintenance(c, now) is not None


def _cluster_may_start(c: Cluster | None, state: State) -> bool:
    """A cluster's switches (and its maintenance windows) gate its backups and the pulls of its guests."""
    return c is not None and c.mode in _ACTIVE_MODES and not _cluster_held(c, state.now) and not _globally_held(state)


def _duties_allowed(ctx: _Ctx, d: Datastore) -> bool:
    """Datastore duties are held by the datastore's own switch, an unknown
    datastore, PBS maintenance and the global switch, never by a cluster's."""
    return d.mode in _ACTIVE_MODES and d.known and not _pbs_held(ctx, d.key[0]) and not _globally_held(ctx.state)


def requested(state: State) -> dict[tuple[int, int], BackupRequest]:
    """(cluster id, vmid) -> the guest's open request that counts at `state.now` (the oldest one)."""
    out: dict[tuple[int, int], BackupRequest] = {}
    for r in sorted(state.backup_requests, key=lambda r: (r.requested_at, r.id)):
        if r.not_before <= state.now < r.expires_at:
            out.setdefault((r.cluster_id, r.vmid), r)
    return out


def _request_of(ctx: _Ctx, g: Guest) -> BackupRequest | None:
    """The guest's request that may make it a candidate now: one of run `night` only inside the night window."""
    request = ctx.requests.get((g.cluster_id, g.vmid))
    cluster = ctx.clusters.get(g.cluster_id)
    if request is None or cluster is None or cluster.mode != "active":  # never played through in a dry run
        return None
    return request if request.run == "now" or in_night(cluster, ctx.state.now) else None


def _backup_candidates(ctx: _Ctx) -> list[Guest]:
    """Due guests, and guests with a request, that may be started at all, before resources are checked."""
    out = []
    for g in ctx.state.guests:
        cluster = ctx.clusters.get(g.cluster_id)
        if not g.plan.backup or g.target is None or g.gone:  # gone from PVE: never due
            continue
        request = _request_of(ctx, g)
        if g.needs_attention and request is None:
            continue
        if not _cluster_may_start(cluster, ctx.state):
            continue
        snaps = ctx.state.snaps.get(g.target)
        # stage 3: no new backup outside the night window - but an hourly guest's slot (D1: the exception, it
        # starts inside the daytime window only) and a request of run `now`
        if not in_night(cluster, ctx.state.now) and not hourly_due(g, snaps) and request is None:
            continue
        # stage 3 A8: a gap before the retry (not for a request: a human asked)
        if g.attempts and request is None and _held_back(ctx, "backup", g.target):
            continue
        if ctx.occ.has_group("backup", g.target):  # its backup is running right now
            continue
        if g.target in ctx.state.open_backup_groups:  # an own backup of it is still open (not settled yet)
            continue
        if request is not None or is_due(g, snaps, cluster):
            out.append(g)
    return out


def _due_class(ctx: _Ctx, g: Guest) -> int:
    """D2: hourly-due first, then daily, then weekly."""
    if hourly_due(g, ctx.state.snaps.get(g.target)):
        return 0
    return 2 if g.plan.cadence == "weekly" else 1


def _sort_key(ctx: _Ctx, g: Guest) -> tuple:
    request = _request_of(ctx, g)
    return (
        # a backup on request goes before every other due one, the oldest request first
        (0, request.requested_at, request.id) if request is not None else (1, _NEVER, 0),
        _due_class(ctx, g),  # hourly-due, then all dailies, then the weeklies
        expected_backup_s(g),
        _last_backup(ctx.state.snaps.get(g.target)),  # never backed up = oldest
        g.cluster_id,
        g.vmid,
    )


def _can_start(ctx: _Ctx, g: Guest) -> bool:
    now = ctx.state.now
    node = ctx.nodes.get((g.cluster_id, g.node))
    if node is None or not node.online or _active(node.maintenance_until, now):
        return False
    if _active(node.settle_until, now):  # stage 3: an emergency job's run just ended on the node
        return False
    if ctx.occ.node_busy(g.cluster_id, g.node):
        return False
    pbs_host, store = g.target[0], g.target[1]
    ds = ctx.datastores.get((pbs_host, store))
    if ds is None or not ds.known:
        return False
    if _pbs_held(ctx, pbs_host):
        return False
    return ctx.occ.ds_backups(ds.key) < backup_slots(ds, ctx.occ.count(ds.key, "verify") > 0)


def _fresh_can_start(ctx: _Ctx, fresh: Iterable[Guest]) -> bool:
    """A guest that failed once this backup day goes to the end of its node's
    queue: it waits while a due guest of that node without a failure could start
    now. A fresh guest that cannot start (target datastore unknown, missing,
    full, PBS in maintenance) does not hold the retry back; a start makes the
    node busy, so "fresh first when it can run, otherwise the retry" follows."""
    return any(_can_start(ctx, f) for f in fresh)


def _plan_backups(ctx: _Ctx) -> None:
    candidates = sorted(_backup_candidates(ctx), key=lambda g: _sort_key(ctx, g))
    fresh_by_node: dict[tuple[int, str], list[Guest]] = {}
    for g in candidates:
        if g.attempts == 0:
            fresh_by_node.setdefault((g.cluster_id, g.node), []).append(g)
    for g in candidates:
        request = _request_of(ctx, g)
        if g.attempts >= 1 and request is None and _fresh_can_start(ctx, fresh_by_node.get((g.cluster_id, g.node), ())):
            continue
        if not _can_start(ctx, g):
            continue
        if request is not None:
            reason = REQUESTED
        elif g.attempts >= 1:
            reason = "retry"
        elif hourly_due(g, ctx.state.snaps.get(g.target)):
            reason = "due_hourly"
        else:
            reason = "due_weekly" if g.plan.cadence == "weekly" else "due_daily"
        ctx.emit(
            Action(
                kind="start_backup",
                ds=(g.target[0], g.target[1]),
                ns=g.target[2],
                group=g.target[3],
                node=g.node,
                cluster_id=g.cluster_id,
                reason=reason,
            )
        )


# --- backups on request: why one does not start ---

REQUESTED = "requested"  # the reason of a start_backup (and of the protect) made for a request
REQUEST_OVER = "request_over"  # the reason of the unprotect when a request's protection is over


def _request_wait(ctx: _Ctx, r: BackupRequest, g: Guest | None) -> str:
    """Why an open request does not start (checked in this order, the first match wins)."""
    state = ctx.state
    if g is None or g.gone:
        return "guest_gone"
    if g.target is None or not g.plan.backup:
        return "no_target"
    c = ctx.clusters.get(g.cluster_id)
    if c is None or c.mode != "active":  # a request is never played through in a dry run
        return "cluster_off"
    if state.now >= r.expires_at:
        pass  # asked why it never started: what holds now, whatever the clock says
    elif state.now < r.not_before or (r.run == "night" and not in_night(c, state.now)):
        return "not_yet"
    if state.global_stopped:
        return "global_stop"
    if _active(state.global_pause_until, state.now):
        return "global_pause"
    if c.stopped:
        return "cluster_stopped"
    if _active(c.pause_until, state.now):
        return "cluster_paused"
    if in_maintenance(c, state.now) is not None:
        return "cluster_maintenance"
    if g.target in state.open_backup_groups or any(
        t.kind == "backup" and (*t.ds, t.ns, t.group) == g.target for t in state.tasks
    ):
        return "backup_running"
    node = ctx.nodes.get((g.cluster_id, g.node))
    if node is None or not node.online:
        return "node_offline"
    if _active(node.maintenance_until, state.now):
        return "node_maintenance"
    if _active(node.settle_until, state.now) or ctx.occ.node_busy(g.cluster_id, g.node):
        return "node_busy"
    ds = ctx.datastores.get((g.target[0], g.target[1]))
    if ds is None or not ds.known:
        return "datastore_unknown"
    if _pbs_held(ctx, g.target[0]):
        return "pbs_maintenance"
    return "slot_full"


def request_holds(state: State, *, why_expired: bool = False) -> dict[int, str]:
    """Request id -> why it does not start with this plan ("" = it starts), for every open request. The
    resources are judged after the plan's backups were chosen: a node another requested guest took is busy.
    `why_expired`: a request whose time is over gets what holds it now instead of "expired" ("slot_full",
    the last reason of the list, means none of the others: then "expired" stays)."""
    ctx = _Ctx.build(state)
    _plan_backups(ctx)
    started = {(a.cluster_id, a.group) for a in ctx.actions if a.kind == "start_backup" and a.reason == REQUESTED}
    guests = {(g.cluster_id, g.vmid): g for g in state.guests}
    out: dict[int, str] = {}
    for r in state.backup_requests:
        g = guests.get((r.cluster_id, r.vmid))
        current = ctx.requests.get((r.cluster_id, r.vmid))
        if g is not None and current is not None and current.id == r.id and (g.cluster_id, g.group) in started:
            out[r.id] = ""
        elif state.now >= r.expires_at:
            why = _request_wait(ctx, r, g) if why_expired else "expired"
            out[r.id] = "expired" if why == "slot_full" else why
        else:
            out[r.id] = _request_wait(ctx, r, g)
    return out


# --- aborts (only these two, only for Backup Sentinel's own tasks) ---


def _abort(ctx: _Ctx, t: Task, reason: str) -> None:
    if not t.upid:  # nothing the executor could abort
        return
    ctx.emit(Action(kind="abort", ds=t.ds, ns=t.ns, group=t.group, upid=t.upid, reason=reason))


def _window_open(r: Route, now: datetime) -> bool:
    """Only `window_open=False` or an end that has passed closes a window; an
    open window with an unknown end stays open (an observer hiccup must not
    abort a pull of many hours)."""
    return r.window_open and (r.window_end is None or r.window_end > now)


def _pull_window_closed(ctx: _Ctx, t: Task) -> bool:
    """Whether a running pull has no open window. Its routes are found through
    the guests whose offsite group it pulls (their namespace may differ from
    the route's); a guest's route that no longer exists has no window. Without
    a matching guest, by the route's target namespace and source datastore; a
    pull matching no route at all is left alone."""
    now = ctx.state.now
    key = (t.ds[0], t.ds[1], t.ns, t.group)
    ids = {g.route_id for g in ctx.state.guests if g.offsite == key and g.route_id is not None}
    if ids:
        return not any(_window_open(r, now) for r in ctx.state.routes if r.id in ids)
    dst = (t.ds[0], t.ds[1], t.ns)
    routes = [r for r in ctx.state.routes if r.dst == dst and (t.src is None or (r.src[0], r.src[1]) == t.src)]
    return bool(routes) and not any(_window_open(r, now) for r in routes)


def _abort_syncs_at_window_end(ctx: _Ctx) -> None:
    for t in ctx.state.tasks:
        if t.kind == "sync" and t.ours and _pull_window_closed(ctx, t):
            _abort(ctx, t, "window_end")


# --- offsite sync ---


def _pullable(snaps: Iterable[Snap] | None) -> bool:
    """A pull copies the newest finished snapshot that is verified and encrypted."""
    return any(s.verified is not None and s.encrypted for s in finished(snaps))


def _sync_due(ctx: _Ctx, g: Guest, r: Route) -> bool:
    """One pull per guest per route cycle."""
    last = ctx.state.last_sync.get(g.offsite)
    return last is None or last < r.cycle_start


# --- stage 4: offsite ---


def _pull_may_start(ctx: _Ctx, g: Guest, r: Route) -> bool:
    """A route's pull: the ROUTE's switch makes it real (D2). On an `active` route the guest's cluster holds it
    only by pause, stop and maintenance (its mode is not consulted: a dry-run cluster's guests are pulled for
    real); on a route in dry run the cluster's switches gate it as in stage 1. A route `off` pulls nothing. The
    global switches hold everything."""
    if r.mode == "active":
        c = ctx.clusters.get(g.cluster_id)
        return c is not None and not _cluster_held(c, ctx.state.now) and not _globally_held(ctx.state)
    return r.mode == "dry_run" and _cluster_may_start(ctx.clusters.get(g.cluster_id), ctx.state)


def _ns_covers(parent: str, ns: str) -> bool:
    return parent == "" or ns == parent or ns.startswith(parent + "/")


def _namespace_pull_running(ctx: _Ctx, key: GroupKey) -> bool:
    """A sync runs into the group's namespace or above it without naming a group (a job's depth and filter are
    unknown, so above counts): the group's pull waits, never runs beside it."""
    return any(
        t.kind == "sync" and t.group == "" and t.ds == (key[0], key[1]) and _ns_covers(t.ns, key[2])
        for t in ctx.state.tasks
    )


def _newest_pullable(snaps: Iterable[Snap] | None) -> Snap | None:
    return max((s for s in finished(snaps) if s.verified is not None and s.encrypted), key=lambda s: s.time,
               default=None)  # fmt: skip


def _nothing_new(ctx: _Ctx, g: Guest) -> bool:
    """The newest pullable source snapshot already has a FINISHED copy (same time) offsite: a pull would copy
    nothing. What an aborted or failed pull left behind (an unfinished snapshot of that time) is no copy: the
    pull is still owed and PBS resumes it there."""
    newest = _newest_pullable(ctx.state.snaps.get(g.target))
    return newest is not None and any(s.time == newest.time for s in finished(ctx.state.snaps.get(g.offsite)))


# --- end stage 4 ---


PIN_DAYS = 14  # a begun pull holds its source snapshot this long (from the snapshot's time)


def _pinned_at(ctx: _Ctx, g: Guest) -> datetime | None:
    """The time of the snapshot the guest's pull was begun with and has not finished (module docstring): the
    newest unfinished snapshot at its offsite group, newer than every finished copy there, that the source still
    has finished and encrypted - on a route that pulls, not older than PIN_DAYS. None: nothing begun."""
    if g.offsite is None or g.target is None or g.route_id is None:
        return None
    r = next((r for r in ctx.state.routes if r.id == g.route_id), None)
    if r is None or r.mode not in _ACTIVE_MODES:
        return None
    there = ctx.state.snaps.get(g.offsite) or ()
    copied = max((s.time for s in there if s.ended is not None), default=None)
    begun = max((s.time for s in there if s.ended is None and (copied is None or s.time > copied)), default=None)
    if begun is None or ctx.state.now - begun >= timedelta(days=PIN_DAYS):
        return None
    if not any(s.time == begun and s.encrypted for s in finished(ctx.state.snaps.get(g.target))):
        return None
    return begun


def pinned(ctx: _Ctx, key: GroupKey) -> datetime | None:
    """`_pinned_at` for a group that is the source or the target of a begun pull (the latest, if several)."""
    found = [at for g in ctx.writers().get(key, ()) if (at := _pinned_at(ctx, g)) is not None]
    return max(found, default=None)


def _pin_holds_verify(ctx: _Ctx, key: GroupKey) -> bool:
    """The SOURCE group of a begun pull is not verified while the pinned snapshot is its newest verified one: a
    verify would mark a newer snapshot and PBS would begin that one. Where a newer one is verified already (or
    the pinned one is not), holding the verify keeps nothing."""
    for g in ctx.writers().get(key, ()):
        if g.target != key or (at := _pinned_at(ctx, g)) is None:
            continue
        newest = _newest_pullable(ctx.state.snaps.get(key))
        if newest is not None and newest.time == at:
            return True
    return False


def _sync_candidates(ctx: _Ctx) -> list[tuple[Guest, Route]]:
    routes = {r.id: r for r in ctx.state.routes}
    out = []
    for g in ctx.state.guests:
        if g.route_id is None or g.offsite is None or g.target is None:
            continue
        r = routes.get(g.route_id)
        if r is None or not _window_open(r, ctx.state.now):
            continue
        # --- stage 4: offsite ---
        if not _pull_may_start(ctx, g, r):
            continue
        if ctx.occ.has_group("sync", g.offsite):  # its pull is running right now
            continue
        if _held_back(ctx, "sync", g.offsite):
            continue
        if _namespace_pull_running(ctx, g.offsite) or _nothing_new(ctx, g):
            continue
        # --- end stage 4 ---
        if _sync_due(ctx, g, r) and _pullable(ctx.state.snaps.get(g.target)):
            out.append((g, r))
    return out


def _sync_estimate(ctx: _Ctx, g: Guest) -> int | None:
    estimate = ctx.state.sync_est_s.get(g.offsite)
    return estimate if estimate and estimate > 0 else None


def _copy_day(ctx: _Ctx, g: Guest) -> date:
    """The day of the guest's newest finished offsite copy (in UTC); none yet counts as the oldest."""
    newest = max((s.time for s in finished(ctx.state.snaps.get(g.offsite))), default=None)
    return date.min if newest is None else newest.astimezone(UTC).date()


def _sync_sort_key(ctx: _Ctx, g: Guest) -> tuple:
    """Interrupted pulls first (the one waiting longest first), then the oldest offsite copy first (by day; no
    copy yet before all) - a window too short for every pull must not leave the same guests behind each time -,
    among those of one day the shortest estimate first, unknown last."""
    first_abort = ctx.state.interrupted_pulls.get(g.offsite)
    estimate = _sync_estimate(ctx, g)
    return (first_abort is None, first_abort or _NEVER, _copy_day(ctx, g), estimate is None, estimate or 0, g.offsite)


# --- interrupted pulls: resumed first; the destination's GC and a long verify on a slow one wait for them ---

# A GC on the destination waits for an interrupted pull at most this long, counted from the streak's first abort.
GC_HOLD_FOR_PULL_DAYS = 14
GC_WAITS_FOR_PULL = "gc_waits_for_pull"
VERIFY_WAITS_FOR_PULL = "verify_waits_for_pull"


def _waiting_pulls(ctx: _Ctx, ds: DsKey) -> list[tuple[datetime, GroupKey, Route]]:
    """The interrupted pulls into `ds` (`State.interrupted_pulls`) still due on a route that pulls (mode active or
    dry run) whose streak began less than GC_HOLD_FOR_PULL_DAYS ago: (first abort, offsite group, route), the one
    waiting longest first. PBS keeps the chunks a pull fetched until a GC finds them unreferenced (after about a
    day): while one of these waits, the next attempt must find them."""
    now = ctx.state.now
    routes = {r.id: r for r in ctx.state.routes}
    found: dict[tuple[GroupKey, int], tuple[datetime, GroupKey, Route]] = {}
    for g in ctx.state.guests:
        if g.offsite is None or g.route_id is None or (g.offsite[0], g.offsite[1]) != ds:
            continue
        first = ctx.state.interrupted_pulls.get(g.offsite)
        r = routes.get(g.route_id)
        if first is None or r is None or r.mode not in _ACTIVE_MODES or not _sync_due(ctx, g, r):
            continue
        if now - first < timedelta(days=GC_HOLD_FOR_PULL_DAYS):
            found[(g.offsite, r.id)] = (first, g.offsite, r)
    return sorted(found.values(), key=lambda f: (f[0], f[1], f[2].id))


def _next_pull_window(ctx: _Ctx, waiting: Iterable[tuple[datetime, GroupKey, Route]]) -> datetime:
    """When the earliest of these pulls' windows opens: now while one is open; unknown (closed, no next start)
    counts as now - a verify must not block a window it cannot see."""
    now = ctx.state.now
    return min((now if _window_open(r, now) or r.next_open is None else r.next_open) for _f, _k, r in waiting)


def _sync_end_ok(ctx: _Ctx, d: DsKey) -> bool:
    """One end of a pull: known, PBS not in maintenance, and on a slow datastore no backup; beside a verify
    there exactly ONE pull (into it or out of it, running or chosen in this plan) - a verify of a large group
    runs for days and must not hold every pull back, but several pulls beside it would starve it. A GC does not
    hold a pull back."""
    store = ctx.datastores.get(d)
    if store is None or not store.known or _pbs_held(ctx, d[0]):
        return False
    if not store.slow:
        return True
    if ctx.occ.count(d, "backup"):
        return False
    return not (ctx.occ.count(d, "verify") and ctx.occ.count(d, "sync"))


def _ends_ok(ctx: _Ctx, g: Guest) -> bool:
    """Both ends of the guest's pull (`_sync_end_ok`); on a slow target not into the very group a verify reads."""
    src, dst = (g.target[0], g.target[1]), (g.offsite[0], g.offsite[1])
    if not (_sync_end_ok(ctx, src) and _sync_end_ok(ctx, dst)):
        return False
    store = ctx.datastores.get(dst)
    return not (store is not None and store.slow and ctx.occ.has_group("verify", g.offsite))


def _line_free(ctx: _Ctx, src: DsKey, dst: DsKey) -> bool:
    """Per PBS at most N pulls into it and N out of it; directions are independent. Per link (this source PBS
    into this target PBS) at most the target's `pulls_per_link`, where one is set: so several sources share a
    target instead of the first one taking every place."""
    limits = ctx.state.pulls_per_direction
    on_link = ctx.state.pulls_per_link.get(dst[0])
    if on_link is not None and ctx.occ.pulls_on_link.get((src[0], dst[0]), 0) >= on_link:
        return False
    return ctx.occ.pulls_into.get(dst[0], 0) < limits.get(dst[0], 1) and ctx.occ.pulls_out_of.get(
        src[0], 0
    ) < limits.get(src[0], 1)


def _too_long_for_any_window(ctx: _Ctx, g: Guest, r: Route) -> bool:
    estimate = _sync_estimate(ctx, g)
    return estimate is not None and r.longest_window_s is not None and estimate > r.longest_window_s


def _may_start_in_window(ctx: _Ctx, g: Guest, r: Route) -> bool:
    """A pull with a known estimate that does not fit the rest of this window
    waits for a window with enough room. One that fits no window at all is
    started anyway (aborted at window end, resumed next time), and so is one
    without an estimate, in a window whose end is unknown, or interrupted."""
    estimate = _sync_estimate(ctx, g)
    if estimate is None or r.window_end is None or _too_long_for_any_window(ctx, g, r):
        return True
    if g.offsite in ctx.state.interrupted_pulls:  # an interrupted pull takes the whole window: it resumes
        return True
    return estimate <= (r.window_end - ctx.state.now).total_seconds()


def _sync_reason(ctx: _Ctx, g: Guest, r: Route) -> str:
    """Pulls the UI should warn about: no estimate, or longer than any window."""
    if _sync_estimate(ctx, g) is None:
        return "unknown_estimate"
    return "too_long_for_any_window" if _too_long_for_any_window(ctx, g, r) else ""


def _plan_syncs(ctx: _Ctx) -> None:
    candidates = sorted(_sync_candidates(ctx), key=lambda gr: _sync_sort_key(ctx, gr[0]))
    for g, r in candidates:
        if ctx.occ.has_group("sync", g.offsite):  # another guest with the same offsite group won
            continue
        src, dst = (g.target[0], g.target[1]), (g.offsite[0], g.offsite[1])
        if not _ends_ok(ctx, g):
            continue
        if not _line_free(ctx, src, dst) or not _may_start_in_window(ctx, g, r):
            continue
        ctx.emit(
            Action(
                kind="start_sync",
                ds=dst,
                ns=g.offsite[2],
                group=g.offsite[3],
                cluster_id=g.cluster_id,
                route_id=r.id,
                reason=_sync_reason(ctx, g, r),
                src=src,
                src_ns=g.target[2],  # stage 4: the source namespace the pull reads
            )
        )


# --- verify ---


def _outdated(s: Snap, d: Datastore, now: datetime) -> bool:
    """PBS's `outdated-after` rule: whole days since the verification > the re-check age."""
    return s.verified is not None and (now - s.verified) // timedelta(days=1) > d.verify_recheck_days


def _retry_due(s: Snap, now: datetime) -> bool:
    return s.verify_failed_at is not None and now - s.verify_failed_at >= timedelta(days=VERIFY_FAILED_RETRY_DAYS)


def _needs_verify(s: Snap, d: Datastore, now: datetime) -> bool:
    """Open: never verified here, outdated, or failed long enough ago (a recent failure waits)."""
    if s.verify_failed_at is not None:
        return _retry_due(s, now)
    return s.verified is None or _outdated(s, d, now)


def verify_count(action: Action, snaps: Sequence[Snap] | None, d: Datastore | None, now: datetime) -> int | None:
    """How many snapshots the verify this action starts will really check - known before it runs: the one it
    names; with PBS's filter off every finished snapshot of the group; else what the filter takes (never
    verified here, or verified longer ago than the re-check age - a failed one is not taken again by it).
    None where the group's snapshots are not known."""
    if action.snapshots:
        return len(action.snapshots)
    done = finished(snaps)
    if not done:
        return None
    if not action.ignore_verified:
        return len(done)
    return sum(
        1 for s in done
        if (s.verified is None and s.verify_failed_at is None) or (d is not None and _outdated(s, d, now))
    )  # fmt: skip


def _being_written(ctx: _Ctx, key: GroupKey) -> bool:
    """A backup into the group, or a pull into it, runs or is chosen in this plan."""
    return ctx.occ.has_group("backup", key) or ctx.occ.has_group("sync", key)


VERIFY_DEFAULT_S = 3600  # a group without a verify on record: one hour (as the dry run's UNKNOWN_S)
VERIFY_WAIT_MARGIN = timedelta(minutes=30)  # a verify must end this long before the write to not wait for it
VERIFY_WAIT_LEAD_MAX = timedelta(hours=8)  # a verify never waits longer than this for a write still to start
VERIFY_WAIT_MAX = timedelta(hours=12)  # nor for a pending write: from the backup day's start / the snapshot's end
WAIT_BACKUP = "backup"
WAIT_PULL = "pull"
WAIT_PINNED = "pinned"  # the group is the source of a begun pull: no verify until its snapshot is copied


def _next_backup(ctx: _Ctx, g: Guest) -> datetime | None:
    """When the guest's next backup is expected to start: `now` while it is pending (due in the night window,
    for at most VERIFY_WAIT_MAX after the backup day's start), else the start of the next backup day (a
    weekly guest not due: of the next backup week). None: no backup is coming that a verify should wait for -
    an hourly guest (its next backup is always near), a guest gone, excluded or needing attention, its node
    offline or in maintenance, its retry in the back-off gap, its own backup still open, a cluster not
    conducted or held (now or at that start), the global switches."""
    state, now = ctx.state, ctx.state.now
    if g.plan.cadence == "hourly" or not g.plan.backup or g.target is None or g.needs_attention or g.gone:
        return None
    c = ctx.clusters.get(g.cluster_id)
    if not _cluster_may_start(c, state):
        return None
    node = ctx.nodes.get((g.cluster_id, g.node))
    if node is None or not node.online or _active(node.maintenance_until, now):
        return None
    if (g.attempts and _held_back(ctx, "backup", g.target)) or g.target in state.open_backup_groups:
        return None
    if night_due(g, state.snaps.get(g.target), c):
        if in_night(c, now) and now - c.day_start < VERIFY_WAIT_MAX:
            return now
        start = c.day_start + timedelta(days=1)
    elif g.plan.cadence == "weekly":
        start = c.week_start + timedelta(days=7)
    else:
        start = c.day_start + timedelta(days=1)
    return None if _cluster_held(c, start) else start


def _next_pull(ctx: _Ctx, g: Guest) -> datetime | None:
    """When the route's next pull of the guest's offsite group is expected: not before the route's next cycle
    when this one's pull is done, not before the window opens (`Route.next_open`), and only for a write to
    copy - a finished, encrypted source snapshot newer than every copy that ended within VERIFY_WAIT_MAX, or
    the source's next backup (`_next_backup`: backup -> pull). None: no pull is coming (route unknown, off or
    held, the pull in its back-off, nothing to copy)."""
    state, now = ctx.state, ctx.state.now
    r = next((r for r in state.routes if r.id == g.route_id), None)
    if r is None or g.offsite is None or g.target is None or not _pull_may_start(ctx, g, r):
        return None
    if _held_back(ctx, "sync", g.offsite):
        return None
    copied = max((s.time for s in finished(state.snaps.get(g.offsite))), default=None)  # unfinished: no copy
    new = [s for s in finished(state.snaps.get(g.target)) if s.encrypted and (copied is None or s.time > copied)]
    writes = []
    if new and now - max(s.ended for s in new) < VERIFY_WAIT_MAX:
        writes.append(now)
    if (backup := _next_backup(ctx, g)) is not None:
        writes.append(backup)
    if not writes:
        return None
    at = max(min(writes), now if _sync_due(ctx, g, r) else r.cycle_start + timedelta(days=7))
    if _window_open(r, now):
        return at
    return None if r.next_open is None else max(at, r.next_open)


def verify_wait(ctx: _Ctx, key: GroupKey) -> str:
    """Why a verify of the group waits now (WAIT_PINNED / WAIT_BACKUP / WAIT_PULL), "" when it does not: the
    group is the source of a begun pull (`_pin_holds_verify`), or a write of the group is pending or would
    start before the verify ended (see the module docstring)."""
    if _pin_holds_verify(ctx, key):
        return WAIT_PINNED
    est = ctx.state.verify_est_s.get(key) or VERIFY_DEFAULT_S
    horizon = ctx.state.now + min(timedelta(seconds=est) + VERIFY_WAIT_MARGIN, VERIFY_WAIT_LEAD_MAX)
    for g in ctx.writers().get(key, ()):
        if g.target == key and (at := _next_backup(ctx, g)) is not None and at < horizon:
            return WAIT_BACKUP
        if g.offsite == key and (at := _next_pull(ctx, g)) is not None and at < horizon:
            return WAIT_PULL
    return ""


def verify_waits(state: State) -> dict[GroupKey, str]:
    """The groups with an open snapshot on a datastore whose duties may start that wait for a write
    (`verify_wait`) -> why: for the Run tab. A group held for another reason (its back-off, a failed verify
    with nothing changed since) is left out: that reason is the one to show."""
    ctx = _Ctx.build(state)
    out = {}
    for d in ctx.maintained():
        for key, snaps in state.snaps.items():
            done = finished(snaps)
            if key[:2] != d.key or not any(_needs_verify(s, d, state.now) for s in done):
                continue
            if not _verify_turn(
                d, done, state.now, key in state.verify_cut
            ):  # not its turn by the cadence: it waits for nothing
                continue
            if key in state.verify_unchanged or _held_back(ctx, "verify", key):
                continue
            if why := verify_wait(ctx, key):
                out[key] = why
    return out


# Why a group with an open snapshot is not verified right now, in the order the reasons are checked.
VERIFY_HOLDS = (
    "running", "backoff", "unchanged", "turn", "written", WAIT_PINNED, WAIT_BACKUP, WAIT_PULL, "fit", "busy",
    "night", "gc", "queue", "next",
)  # fmt: skip


def verify_holds(state: State) -> dict[GroupKey, tuple[str, datetime | None, int]]:
    """Every group with an open snapshot on a datastore whose duties may start -> (one of VERIFY_HOLDS, the
    moment it names where it has one, how many verifies come before it): what stands between the group and its
    next verify, by the planner's own rules. For the Run tab: an aborted or failed verify says there when and
    why its next try comes - nobody has to ask. A group with nothing open is left out (nothing is owed)."""
    ctx = _Ctx.build(state)
    now = state.now
    out: dict[GroupKey, tuple[str, datetime | None, int]] = {}
    for d in ctx.maintained():
        order = _verify_order(ctx, d)
        may_start = _verify_may_start(ctx, d)
        day = _backup_day(ctx, d)
        for key, all_snaps in state.snaps.items():
            done = finished(all_snaps)
            if key[:2] != d.key or not any(_needs_verify(s, d, now) for s in done):
                continue
            until = state.not_before.get(("verify", key))
            hold: tuple[str, datetime | None, int]
            if ctx.occ.has_group("verify", key):
                hold = ("running", None, 0)
            elif _active(until, now):
                hold = ("backoff", until, 0)
            elif key in state.verify_unchanged:
                hold = ("unchanged", None, 0)
            elif not _verify_turn(d, done, now, key in state.verify_cut):
                last = max((s.verified for s in done if s.verified is not None), default=None)
                turn = last + timedelta(days=d.verify_every_days) - VERIFY_EVERY_SLACK if last else None
                hold = ("turn", turn, 0)
            elif _being_written(ctx, key):
                hold = ("written", None, 0)
            elif why := verify_wait(ctx, key):
                hold = (why, None, 0)
            elif key not in order:  # would not end before the next backup day starts
                hold = ("fit", day[1] if day else None, 0)
            elif ctx.occ.count(d.key, "verify") or ctx.occ.count(d.key, "gc"):
                hold = ("busy", None, order.index(key))
            elif not may_start:
                hold = ("night" if _night_still_due(ctx, d) else "gc" if _gc_due(ctx, d) else "busy", None, 0)
            elif order.index(key):
                hold = ("queue", None, order.index(key))
            else:
                hold = ("next", None, 0)
            out[key] = hold
    return out


# Why a pull that is still owed in this cycle is not running right now, in the order the reasons are checked.
PULL_HOLDS = ("running", "not_pullable", "window", "held", "backoff", "namespace", "busy", "line", "fit", "next")


def _pull_hold(ctx: _Ctx, g: Guest, r: Route) -> str:
    """One of `PULL_HOLDS` for a guest whose pull of this cycle is still owed."""
    if ctx.occ.has_group("sync", g.offsite):
        return "running"
    if not _pullable(ctx.state.snaps.get(g.target)):
        return "not_pullable"
    if not _window_open(r, ctx.state.now):
        return "window"
    if not _pull_may_start(ctx, g, r):
        return "held"
    if _held_back(ctx, "sync", g.offsite):
        return "backoff"
    if _namespace_pull_running(ctx, g.offsite):
        return "namespace"
    src, dst = (g.target[0], g.target[1]), (g.offsite[0], g.offsite[1])
    if not _ends_ok(ctx, g):
        return "busy"
    if not _line_free(ctx, src, dst):
        return "line"
    return "next" if _may_start_in_window(ctx, g, r) else "fit"


def pull_holds(state: State) -> list[dict[str, Any]]:
    """Per active route with pulls still owed in this cycle (the newest pullable snapshot of a guest is not
    offsite and the group was not pulled since the cycle began): {"src", "dst", "counts": {reason: groups}} with
    the reasons of `PULL_HOLDS` - what the Run tab says when "nothing happens". A group pulled in this cycle is
    not counted (its copy ages until the next cycle: the normal state), nor one whose copy is current; a group
    several guests share counts once."""
    ctx = _Ctx.build(state)
    routes = {r.id: r for r in state.routes if r.mode == "active"}
    found: dict[int, dict[GroupKey, str]] = {}
    for g in state.guests:
        r = routes.get(g.route_id) if g.route_id is not None else None
        if r is None or g.offsite is None or g.target is None:
            continue
        # A pull that runs counts as running until it ends: the listing shows its unfinished copy long before
        # (seen live: three pulls ran, the line said "1 running").
        if not ctx.occ.has_group("sync", g.offsite) and (_nothing_new(ctx, g) or not _sync_due(ctx, g, r)):
            continue  # its copy is current, or it was pulled in this cycle: nothing owed
        found.setdefault(r.id, {}).setdefault(g.offsite, _pull_hold(ctx, g, r))
    out = []
    for rid in sorted(found):
        counts: dict[str, int] = {}
        for why in found[rid].values():
            counts[why] = counts.get(why, 0) + 1
        out.append({"src": routes[rid].src, "dst": routes[rid].dst, "counts": counts})
    return out


def pull_waits(state: State) -> list[dict[str, Any]]:
    """The duties held for an interrupted pull, per datastore whose duties may start: what the Run tab says.
    {"reason": GC_WAITS_FOR_PULL, "ds", "group" (the pull's offsite group), "until" (the hold's end)} for a GC
    due by its interval; {"reason": VERIFY_WAITS_FOR_PULL, "ds", "group", "until" (the window start)} for a slow
    datastore with a verify that would start but must not (`_verify_blocks_pull`). The longest-waiting pull."""
    ctx = _Ctx.build(state)
    out: list[dict[str, Any]] = []
    for d in ctx.maintained():
        waiting = _waiting_pulls(ctx, d.key)
        if not waiting:
            continue
        first, key, _r = waiting[0]
        if _gc_interval_passed(ctx, d):
            until = first + timedelta(days=GC_HOLD_FOR_PULL_DAYS)
            out.append({"reason": GC_WAITS_FOR_PULL, "ds": d.key, "group": key, "until": until})
        held = _verify_held_for_pull(ctx, d) if d.slow else set()
        mine = [w for w in waiting if w[1] in held]  # the verify held is the one of the pull's own group
        if mine:
            out.append({"reason": VERIFY_WAITS_FOR_PULL, "ds": d.key, "group": mine[0][1],
                        "until": _next_pull_window(ctx, mine)})  # fmt: skip
    return out


def _verify_held_for_pull(ctx: _Ctx, d: Datastore) -> set[GroupKey]:
    """The groups whose verify would start now but for an interrupted pull into them (`_verify_blocks_pull`)."""
    if not _verify_may_start(ctx, d):
        return set()
    return set(_verify_order(ctx, d, pull_hold=False)) - set(_verify_order(ctx, d))


VERIFY_EVERY_SLACK = timedelta(hours=12)  # "every N days" counts from the last verification, less this slack


def _failure_open(snaps: Iterable[Snap]) -> bool:
    """The group's newest snapshot with a verification result FAILED, and a newer finished one is not verified
    yet: only verifying that one cures the failure, so it does not wait for the cadence. (The failed task
    itself verified older snapshots OK - by the cadence the group would have been "verified just now".)"""
    judged = [s for s in snaps if s.verified is not None or s.verify_failed_at is not None]
    if not judged:
        return False
    newest = max(judged, key=lambda s: s.time)
    return newest.verify_failed_at is not None and any(
        s.time > newest.time and s.verified is None and s.verify_failed_at is None for s in snaps
    )


def _verify_turn(d: Datastore, snaps: Iterable[Snap], now: datetime, cut: bool = False) -> bool:
    """Whether the group's turn has come by the datastore's cadence (`verify_every_days`): never verified here,
    a failed snapshot due again, a failure a newer backup can cure (`_failure_open`), or its latest verification
    here at least that many days ago (less VERIFY_EVERY_SLACK, so the turn does not drift later every round).
    One task then takes every snapshot written since: PBS reads a chunk once per task. 0: no cadence.

    `cut` (`State.verify_cut`): the group's latest verify did not end OK. PBS has marked the snapshots that
    run got through as verified - counted from them, the turn would be over and the rest of the group stay
    open for the whole cadence, the group looking covered (seen live 2026-12-22: a verify aborted by a PBS
    shutdown after its first snapshot, "Verify 100 %"). The turn holds until a verify of the group ends OK."""
    if cut or not d.verify_every_days or any(_retry_due(s, now) for s in snaps) or _failure_open(snaps):
        return True
    last = max((s.verified for s in snaps if s.verified is not None), default=None)
    return last is None or now - last >= timedelta(days=d.verify_every_days) - VERIFY_EVERY_SLACK


def _backup_day(ctx: _Ctx, d: Datastore) -> tuple[datetime, datetime] | None:
    """(start of the current backup day, start of the next one) of the clusters whose guests back up into `d`:
    the latest current start, the earliest next one. None: no guest backs up there (an offsite datastore)."""
    starts = {
        c.day_start
        for g in ctx.state.guests
        if g.plan.backup and g.target is not None and not g.gone and (g.target[0], g.target[1]) == d.key
        and (c := ctx.clusters.get(g.cluster_id)) is not None
    }  # fmt: skip
    return (max(starts), min(starts) + timedelta(days=1)) if starts else None


def _verify_order(ctx: _Ctx, d: Datastore, pull_hold: bool = True) -> list[GroupKey]:
    """The groups whose verify may start now, the longest first (its last successful verify's duration,
    `State.verify_est_s`, else VERIFY_DEFAULT_S; ties: the oldest open snapshot, then the group key). A group
    has open snapshots and its turn by the cadence (`_verify_turn`); one being written (backup or pull into
    it, running or chosen) is not verified now, nor one whose write is about to come (`verify_wait`).

    Planned anew every cycle, to keep the next night's backups free: the first verify of a backup day (none
    started on `d` since the day began, `State.last_verify_start`) is the longest one, whether it fits or not;
    after it only groups expected to end before the next backup day starts - or with an open failure
    (`_failure_open`), or longer than a whole backup day, which do not wait a day for that place. A verify that runs longer than
    expected is not aborted - it ends beside the backups. On a slow datastore an interrupted pull into it holds
    back what would still run when its window opens (`_verify_blocks_pull`; `pull_hold` False: not, for
    `pull_waits`)."""
    now = ctx.state.now
    found: list[tuple[int, datetime, GroupKey]] = []
    for key, all_snaps in ctx.state.snaps.items():
        if (key[0], key[1]) != d.key or _held_back(ctx, "verify", key) or _being_written(ctx, key):
            continue
        if key in ctx.state.verify_unchanged:  # its last own verify failed and nothing changed since
            continue
        snaps = finished(all_snaps)
        pending = [s.time for s in snaps if _needs_verify(s, d, now)]
        if not pending or not _verify_turn(d, snaps, now, key in ctx.state.verify_cut) or verify_wait(ctx, key):
            continue
        found.append((-(ctx.state.verify_est_s.get(key) or VERIFY_DEFAULT_S), min(pending), key))
    found.sort()
    if pull_hold:  # an interrupted pull into a slow `d` waits: no verify that would block its window
        found = [f for f in found if not _verify_blocks_pull(ctx, d, f[2])]
    day = _backup_day(ctx, d)
    if day is None or not found:
        return [key for _est, _at, key in found]
    start, next_start = day
    # A group with an open failure (`_failure_open`) is not held by the fit: its guest has no verified backup
    # since the failure, and the day's "longest first" place may be gone to a short verify that was due earlier.
    # nor is one that fits no day at all (longer than a backup day): it must run regularly all the same, beside
    # the backups if need be, and would otherwise depend on being due at the very moment the day's first starts.
    day_s = (next_start - start).total_seconds()
    fitting = [
        key
        for est, _at, key in found
        if now + timedelta(seconds=-est) <= next_start
        or -est >= day_s
        or _failure_open(finished(ctx.state.snaps.get(key)))
    ]
    if ctx.state.last_verify_start.get(d.key, _NEVER) < start and found[0][2] not in fitting:
        return [found[0][2], *fitting]  # the day's first verify: the longest, although it will not fit
    return fitting


def _verify_blocks_pull(ctx: _Ctx, d: Datastore, key: GroupKey) -> bool:
    """On a SLOW datastore a group is not pulled into while it is verified, and a running verify is never
    aborted: while an interrupted pull into the group `key` waits (`_waiting_pulls`), the verify of that group
    starts only when its estimate (`State.verify_est_s`, its last successful verify) ends VERIFY_WAIT_MARGIN
    before the pull's next window opens (`_next_pull_window`). Without an estimate it does not start (it could
    block the window). Verifies of other groups are not held (until v4.15.2: every verify of the datastore)."""
    if not d.slow:
        return False
    # Only the pull's own group: a pull and a verify of other groups run side by side (one pull beside a verify).
    waiting = [w for w in _waiting_pulls(ctx, d.key) if w[1] == key]
    if not waiting:
        return False
    est = ctx.state.verify_est_s.get(key)
    if not est:
        return True
    return ctx.state.now + timedelta(seconds=est) + VERIFY_WAIT_MARGIN > _next_pull_window(ctx, waiting)


def _verify_may_start(ctx: _Ctx, d: Datastore) -> bool:
    """One verify or GC at a time; on a slow datastore nothing else heavy. A due
    GC holds a new verify back only while the datastore is otherwise free for
    the GC; while other heavy work blocks the GC anyway, verifying goes on."""
    if ctx.occ.count(d.key, "verify") or ctx.occ.count(d.key, "gc"):
        return False
    if _gc_due(ctx, d) and not ctx.occ.heavy(d.key):
        return False
    if _night_still_due(ctx, d):  # verifies start after the night's backups, on a fast datastore too
        return False
    if not d.slow:
        return True
    # A slow datastore: nothing else heavy - but ONE pull (into it or out of it) may run beside the verify, as
    # one pull may start beside a running verify (`_sync_end_ok`).
    if any(ctx.occ.count(d.key, kind) for kind in _HEAVY if kind != "sync"):
        return False
    return ctx.occ.count(d.key, "sync") <= 1


NIGHT_FLOW_GAP = timedelta(minutes=20)  # a backup into the datastore ended this recently: the night still flows


def _backups_flowing(ctx: _Ctx, d: Datastore) -> bool:
    """A backup into `d` runs or is chosen in this plan, or one ended within NIGHT_FLOW_GAP."""
    if ctx.occ.ds_backups(d.key) > 0:
        return True
    since = ctx.state.now - NIGHT_FLOW_GAP
    return any(s.ended >= since for key, snaps in ctx.state.snaps.items() if key[:2] == d.key for s in finished(snaps))


def _night_still_due(ctx: _Ctx, d: Datastore) -> bool:
    """Whether a new verify on `d` waits for the night's backups (the verifies of a backup day start after
    them): backups are flowing into `d`, and a cluster WITH a night window, inside it
    and allowed to start, has a guest still due there that could start - its node online and not in maintenance
    or settling, not in its retry gap, no own backup of it still open. A hold the planner cannot see (the
    executor's guest_refused, target_differs_from_job, guest_locked, permission hold) is bounded by the flow:
    with no backup into `d` for NIGHT_FLOW_GAP the verifies run - unless an own verify on `d` was aborted for a
    backup in this night already (L6, `State.verify_aborted_for_backup`; until v4.7.6 a verify on a slow datastore
    was aborted for a backup): then the hold lasts while a guest is still due, flow or not. A gone guest never
    counts. A running verify is never aborted for a backup."""
    now = ctx.state.now
    due = False
    aborted = ctx.state.verify_aborted_for_backup.get(d.key)
    aborted_tonight = False
    for g in ctx.state.guests:
        if not g.plan.backup or g.target is None or g.needs_attention or g.gone or (g.target[0], g.target[1]) != d.key:
            continue
        cluster = ctx.clusters.get(g.cluster_id)
        if cluster is None or cluster.night_end is None or not _cluster_may_start(cluster, ctx.state):
            continue
        if not in_night(cluster, now):
            continue
        node = ctx.nodes.get((g.cluster_id, g.node))
        if node is None or not node.online or _active(node.maintenance_until, now) or _active(node.settle_until, now):
            continue
        if (g.attempts and _held_back(ctx, "backup", g.target)) or g.target in ctx.state.open_backup_groups:
            continue
        if night_due(g, ctx.state.snaps.get(g.target), cluster):  # an hourly slot never holds a verify back
            due = True
            # L6: a verify was aborted for a backup in this night already - hold the rest of it, flow or not
            aborted_tonight = aborted_tonight or (aborted is not None and aborted >= cluster.day_start)
    return due and (aborted_tonight or _backups_flowing(ctx, d))


DEFAULT_READ_THREADS = 4  # a verify's readers where the datastore's setting is empty


def _verify_action(ctx: _Ctx, d: Datastore, key: GroupKey) -> Action:
    """All open snapshots of the group in one task (PBS reads a chunk once per
    task). On a backup namespace PBS's filter picks them (`ignore-verified` +
    `outdated-after`) — unless a failed snapshot is due again, which the filter
    would skip. On a namespace a sync writes into the filter cannot be trusted
    at all. With the filter off exactly one open snapshot is named, two or more
    make one group task that re-verifies the group (never one task per snapshot)."""
    # Four readers unless set otherwise: measured on a RAID 5 of four HDDs behind 10 GbE, one reader kept the
    # disks 46 % busy, two 69 %, three 82 %, and whole verifies read faster with each reader up to four.
    read_threads = (d.verify_read_threads or DEFAULT_READ_THREADS) if d.read_threads_known else None
    now = ctx.state.now
    open_snaps = [s for s in finished(ctx.state.snaps.get(key)) if _needs_verify(s, d, now)]
    if key[2] not in d.pull_namespaces and not any(_retry_due(s, now) for s in open_snaps):
        return Action(
            kind="start_verify",
            ds=d.key,
            ns=key[2],
            group=key[3],
            ignore_verified=True,
            outdated_after_days=d.verify_recheck_days,
            read_threads=read_threads,
        )
    open_ = sorted(s.time for s in open_snaps)
    return Action(
        kind="start_verify",
        ds=d.key,
        ns=key[2],
        group=key[3],
        snapshots=tuple(open_) if len(open_) == 1 else (),
        ignore_verified=False,
        read_threads=read_threads,
    )


def _plan_verifies(ctx: _Ctx) -> None:
    for d in ctx.maintained():
        if not _verify_may_start(ctx, d):
            continue
        order = _verify_order(ctx, d)
        if order:
            ctx.emit(_verify_action(ctx, d, order[0]))


# --- prune ---


def _prune_due(ctx: _Ctx, key: GroupKey) -> bool:
    """A group has a finished snapshot newer than its last prune, whoever wrote it."""
    snaps = finished(ctx.state.snaps.get(key))
    if not snaps:
        return False
    last = ctx.state.last_prune.get(key)
    return last is None or max(s.time for s in snaps) > last


def _group_busy(ctx: _Ctx, key: GroupKey) -> bool:
    """A restore, backup, sync, verify or prune of the group runs or is chosen."""
    return any(ctx.occ.has_group(kind, key) for kind in ("restore", "backup", "sync", "verify", "prune"))


def _prune_order(ctx: _Ctx, key: GroupKey) -> tuple:
    last = ctx.state.last_prune.get(key)
    return (last is not None, last or _NEVER, key)  # never pruned first, then oldest


def _protect_pending(state: State, key: GroupKey) -> bool:
    """A request's backup into the group ended and the snapshot it made is not protected yet (or not even
    identified): the group is not pruned in that gap."""
    if key in state.request_pending_groups:
        return True
    return any(
        group == key and not p.own and not p.release_now and state.now < min(p.until, p.hold_until or p.until)
        for (group, _at), p in state.request_protect.items()
    )


def _plan_prunes(ctx: _Ctx) -> None:
    for d in ctx.maintained():
        if ctx.occ.count(d.key, "gc"):  # deferred while GC runs
            continue
        due = [
            k
            for k in ctx.state.snaps
            if (k[0], k[1]) == d.key
            and _prune_due(ctx, k)
            and not _group_busy(ctx, k)
            and not _held_back(ctx, "prune", k)
            and pinned(ctx, k) is None  # source or target of a begun pull: not pruned, whatever the retention
            and not _protect_pending(ctx.state, k)  # a requested backup's snapshot before its protect
            and ctx.state.retention.get(k)  # no resolved retention: not pruned
        ]
        for key in sorted(due, key=lambda k: _prune_order(ctx, k))[:MAX_PRUNES_PER_DATASTORE]:
            keep = dict(ctx.state.retention[key])
            ctx.emit(Action(kind="prune", ds=d.key, ns=key[2], group=key[3], keep=keep))


# --- garbage collection ---


def _gc_interval_passed(ctx: _Ctx, d: Datastore) -> bool:
    """Due after its interval, unless a failed GC holds it back (`not_before`)."""
    if _held_back(ctx, "gc", (*d.key, "", "")):
        return False
    if d.gc_requested_at is not None:  # asked for ("GC jetzt"): due at once, every other rule stays
        return True
    now = ctx.state.now
    return d.last_gc_end is None or now - d.last_gc_end >= timedelta(days=d.gc_interval_days)


def _gc_due(ctx: _Ctx, d: Datastore) -> bool:
    """Due after its interval (`_gc_interval_passed`) - but not while an interrupted pull into the datastore waits
    (`_waiting_pulls`, at most GC_HOLD_FOR_PULL_DAYS from its first abort): a GC would delete the chunks it
    fetched so far. A GC held so is not due anywhere (it holds no verify and no restore test back either)."""
    return _gc_interval_passed(ctx, d) and not _waiting_pulls(ctx, d.key)


def _plan_gcs(ctx: _Ctx) -> None:
    """GC starts only when due and the datastore is idle: nothing heavy running
    or chosen (a GC included), no prune running and none chosen in this plan
    (prune comes before GC; a prune held back by `not_before` is not chosen, so
    it does not block). Never aborted."""
    for d in ctx.maintained():
        idle = not ctx.occ.heavy(d.key) and not ctx.occ.count(d.key, "prune")
        if _gc_due(ctx, d) and idle and not ctx.occ.chosen("prune", d.key):
            ctx.emit(Action(kind="start_gc", ds=d.key))


def gc_hold(state: State, key: DsKey) -> str:
    """Why the datastore's GC does not start with this plan ("" = it starts), for a GC on request: the first
    match of "not_active", "unknown", "global_stop", "global_pause", "pbs_maintenance", "running", "backoff",
    "pull" (an interrupted pull into it waits), "not_due" (nobody asked and the interval has not passed), a
    heavy task's kind ("backup", "sync", "verify", "restore") or "prune"."""
    ctx = _run(state)
    d = ctx.datastores.get(key)
    if d is None or d.mode != "active":  # a dry run plans the GC too, but starts none
        return "not_active"
    if any(a.kind == "start_gc" and a.ds == key for a in ctx.actions):
        return ""
    if not d.known:
        return "unknown"
    if state.global_stopped:
        return "global_stop"
    if _active(state.global_pause_until, state.now):
        return "global_pause"
    if _pbs_held(ctx, key[0]):
        return "pbs_maintenance"
    if any(t.kind == "gc" and t.ds == key for t in state.tasks):
        return "running"
    if _held_back(ctx, "gc", (*key, "", "")):
        return "backoff"
    if _waiting_pulls(ctx, key):
        return "pull"
    if not _gc_interval_passed(ctx, d):
        return "not_due"
    for kind in _HEAVY:
        if kind != "gc" and ctx.occ.count(key, kind):
            return kind
    return "prune"


# --- protection follows the source ---


def copies_of(guests: Iterable[Guest]) -> tuple[Copy, ...]:
    """State.copies of guests with a target and an offsite copy (the simulator and tests; the observer
    builds them from the database for every cluster)."""
    return tuple(
        Copy(g.cluster_id, g.vmid, g.target, g.offsite)
        for g in guests
        if g.target is not None and g.offsite is not None and g.route_id is not None
    )


def ambiguous_offsite(state: State) -> list[GroupKey]:
    """Offsite groups that copies of DIFFERENT source groups map to: which source a snapshot came from
    cannot be told, so their protection is not managed at all (nor reported as missing)."""
    sources: dict[GroupKey, set[GroupKey]] = {}
    for c in state.copies:
        sources.setdefault(c.offsite, set()).add(c.target)
    return sorted(k for k, v in sources.items() if len(v) > 1)


def _copies(state: State) -> list[Copy]:
    """One copy per offsite group (lowest cluster/vmid), the ambiguous groups left out."""
    ambiguous = set(ambiguous_offsite(state))
    seen: dict[GroupKey, Copy] = {}
    for c in sorted(state.copies, key=lambda c: (c.cluster_id, c.vmid)):
        if c.offsite not in ambiguous:
            seen.setdefault(c.offsite, c)
    return [seen[k] for k in sorted(seen)]


def _protection_wanted(state: State, c: Copy) -> list[tuple[datetime, str]]:
    """(snapshot time, "protect" | "unprotect") of one offsite group (see the module docstring). An unprotect
    only where the protection was set for exactly the guest's current source (provenance, stored)."""
    sources = {s.time: s for s in finished(state.snaps.get(c.target))}
    out = []
    for copy in finished(state.snaps.get(c.offsite)):
        source = sources.get(copy.time)
        if source is None:  # gone at the source (or never there): the copy stays as it is
            continue
        if source.protected is True and copy.protected is False:
            out.append((copy.time, "protect"))
        elif (
            source.protected is False
            and copy.protected is True
            and state.own_protected.get((c.offsite, copy.time)) == c.target[:3]
        ):
            out.append((copy.time, "unprotect"))
    return out


def _request_protection_wanted(state: State) -> list[tuple[GroupKey, datetime, str]]:
    """(group, snapshot time, "protect" | "unprotect") for the snapshots of done requests (see the module
    docstring): protect while it is listed unprotected (or not listed yet), not ours yet and its time is not
    over; unprotect once
    it is ours, listed protected, and its time is over or the operator ended it."""
    out = []
    for (key, at), p in sorted(state.request_protect.items(), key=lambda item: (item[0][1], item[0][0])):
        snap = next((s for s in finished(state.snaps.get(key)) if s.time == at), None)
        over = p.release_now or state.now >= p.until
        if snap is None:
            # not listed yet (the listing lags the backup): protected at once, the executor reads the live flag
            # before it writes. Only for a fresh snapshot - one gone from the listing is not asked for for ever.
            if not p.own and not over and timedelta(0) <= state.now - at < PROTECT_UNLISTED_FOR:
                out.append((key, at, "protect"))
            continue
        if not p.own and not over and snap.protected is False:
            out.append((key, at, "protect"))
        elif p.own and over and snap.protected is True:
            out.append((key, at, "unprotect"))
    return out


def _plan_protection(ctx: _Ctx) -> None:
    allowed = {d.key for d in ctx.maintained()}
    per_ds: dict[DsKey, list[tuple[datetime, Copy, str]]] = {}
    for c in _copies(ctx.state):
        src = ctx.datastores.get((c.target[0], c.target[1]))
        if (c.offsite[0], c.offsite[1]) not in allowed or src is None or not src.known:
            continue
        for at, kind in _protection_wanted(ctx.state, c):
            per_ds.setdefault((c.offsite[0], c.offsite[1]), []).append((at, c, kind))
    left = dict.fromkeys(allowed, MAX_PROTECTS_PER_DATASTORE)
    for key, at, kind in _request_protection_wanted(ctx.state):  # on the snapshot's own datastore
        dskey = (key[0], key[1])
        if left.get(dskey, 0) <= 0:
            continue
        left[dskey] -= 1
        reason = REQUESTED if kind == "protect" else REQUEST_OVER
        ctx.emit(Action(kind=kind, ds=dskey, ns=key[2], group=key[3], snapshots=(at,), reason=reason))
    for dskey, wanted in sorted(per_ds.items()):
        for at, c, kind in sorted(wanted, key=lambda w: (w[0], w[1].offsite))[: left.get(dskey, 0)]:
            reason = "source_protected" if kind == "protect" else "source_unprotected"
            ctx.emit(
                Action(
                    kind=kind,
                    ds=dskey,
                    ns=c.offsite[2],
                    group=c.offsite[3],
                    snapshots=(at,),
                    reason=reason,
                    src=(c.target[0], c.target[1]),
                    src_ns=c.target[2],
                )
            )


@dataclass(frozen=True)
class NoCopy:
    """Snapshots protected at the source without any offsite copy, per offsite group."""

    copy: Copy
    count: int
    newest: datetime


def _reportable(state: State, c: Copy) -> bool:
    """Both datastores readable and the offsite one in dry run or active."""
    datastores = {d.key: d for d in state.datastores}
    src, dst = datastores.get((c.target[0], c.target[1])), datastores.get((c.offsite[0], c.offsite[1]))
    return src is not None and dst is not None and src.known and dst.known and dst.mode in _ACTIVE_MODES


def protected_without_copy(state: State) -> list[NoCopy]:
    """Per offsite group: the snapshots protected at the source that have no copy at all on the offsite
    namespace although the group was pulled successfully after them (a newer one may simply not be due
    yet) - Backup Sentinel does not fetch them (a pull cannot select one older snapshot). Only where the offsite
    datastore is in dry run or active and both datastores are readable; an unknown flag is not reported."""
    out = []
    for c in _copies(state):
        last = state.last_sync.get(c.offsite)
        if last is None or not _reportable(state, c):
            continue
        copies = {s.time for s in state.snaps.get(c.offsite, ())}  # one still being written is a copy too
        missing = [
            s.time
            for s in finished(state.snaps.get(c.target))
            if s.protected is True
            and s.time < last
            and s.time not in copies
            and (c.target, s.time) not in state.request_protect  # a pull takes the newest only: expected
        ]
        if missing:
            out.append(NoCopy(c, len(missing), max(missing)))
    return out


def unknown_protections(state: State) -> list[tuple[Copy, int]]:
    """Per offsite group: copies the listing shows protected after an own protect of unknown outcome while
    the source is no longer protected - whether Backup Sentinel set it cannot be told, so it stays (for a human
    to lift if wanted)."""
    out = []
    for c in _copies(state):
        if not _reportable(state, c):
            continue
        sources = {s.time: s for s in finished(state.snaps.get(c.target))}
        count = sum(
            1
            for s in finished(state.snaps.get(c.offsite))
            if s.protected is True
            and (c.offsite, s.time) in state.own_unknown
            and (c.offsite, s.time) not in state.own_protected
            and getattr(sources.get(s.time), "protected", None) is False
        )
        if count:
            out.append((c, count))
    return out


# --- restore tests (stage 5) ---

RESTORE_START = "restore_start"
RESTORE_NOT_CONDUCTED = "restore_not_conducted"
# Checked in exactly this order; the first match wins.
RESTORE_WAITS = (
    "restore_wait_unknown_datastore",
    "restore_wait_global_stop",
    "restore_wait_global_pause",
    "restore_wait_pbs_maintenance",
    "restore_wait_gc",
    "restore_wait_prune",
    "restore_wait_gc_due",
    "restore_wait_busy_slow",
    "restore_wait_verify_due",
)


def _restore_reason(ctx: _Ctx, want: RestoreWant, d: Datastore) -> str:
    """Why a restore test on a conducted datastore waits ("" = it may start)."""
    occ = ctx.occ
    if not d.known:
        return "restore_wait_unknown_datastore"
    if ctx.state.global_stopped:
        return "restore_wait_global_stop"
    if _active(ctx.state.global_pause_until, ctx.state.now):
        return "restore_wait_global_pause"
    if _pbs_held(ctx, d.key[0]):
        return "restore_wait_pbs_maintenance"
    if occ.count(d.key, "gc"):  # running or chosen
        return "restore_wait_gc"
    if occ.has_group("prune", want.group):
        return "restore_wait_prune"
    if _gc_due(ctx, d) and not occ.heavy(d.key) and not occ.count(d.key, "prune"):
        return "restore_wait_gc_due"
    if d.slow and occ.heavy(d.key) and not _restore_waited_long(ctx, want, d):
        return "restore_wait_busy_slow"
    # A slow datastore that has just become free goes to the verify that is due there, not to the waiting
    # test: verifies first (the queue asks every few seconds, the tick starts a verify once a minute, so the
    # test would always win the gap between two verifies). Only while that verify may really start now.
    if d.slow and _verify_may_start(ctx, d) and _verify_order(ctx, d):
        return "restore_wait_verify_due"
    return ""


RESTORE_SLOW_MAX_WAIT = timedelta(hours=12)


def _restore_waited_long(ctx: _Ctx, want: RestoreWant, d: Datastore) -> bool:
    """Against starvation on a slow datastore (backups and pulls flowing all day, e.g. hourly guests every
    hour): a test queued RESTORE_SLOW_MAX_WAIT ago starts beside backups and pulls - never beside a verify or
    another restore (a GC and a prune of its group were checked before)."""
    if ctx.state.now - want.queued_at < RESTORE_SLOW_MAX_WAIT:
        return False
    return not (ctx.occ.count(d.key, "verify") or ctx.occ.count(d.key, "restore"))


def _judge_restore(ctx: _Ctx, want: RestoreWant) -> RestoreVerdict:
    key = (want.group[0], want.group[1])
    d = ctx.datastores.get(key)
    mode = d.mode if d is not None else "off"
    if d is None or d.mode not in _ACTIVE_MODES:
        return RestoreVerdict(want.run_id, want.group, True, RESTORE_NOT_CONDUCTED, mode, False)
    reason = _restore_reason(ctx, want, d)
    if reason:
        return RestoreVerdict(want.run_id, want.group, False, reason, mode, mode == "active" and want.scheduled)
    return RestoreVerdict(want.run_id, want.group, True, RESTORE_START, mode, False)


def _plan_restore_tests(ctx: _Ctx) -> None:
    """Judge every queued restore test in queue order; the first startable one on a conducted datastore
    occupies it as a heavy `restore` task (single slot: later startable ones occupy nothing). No action."""
    occupied = False
    for want in ctx.state.restore_queue:
        verdict = _judge_restore(ctx, want)
        ctx.restore.append(verdict)
        if verdict.start and verdict.reason == RESTORE_START and not occupied:
            occupied = True
            key = (want.group[0], want.group[1])
            ctx.occ.chosen_on_ds.setdefault(key, set()).add("restore")
            ctx.occ._add("restore", key, want.group[2], want.group[3])


def restore_verdicts(state: State) -> tuple[RestoreVerdict, ...]:
    """One verdict per `state.restore_queue` entry, in queue order."""
    return tuple(_run(state).restore)


def restore_verdict(state: State, want: RestoreWant) -> RestoreVerdict:
    """The verdict of `want`: its entry when it is queued in `state`, else as if appended at the end."""
    if not any(w.run_id == want.run_id for w in state.restore_queue):
        state = replace(state, restore_queue=(*state.restore_queue, want))
    for v in restore_verdicts(state):
        if v.run_id == want.run_id:
            return v
    raise AssertionError("unreachable")  # pragma: no cover
