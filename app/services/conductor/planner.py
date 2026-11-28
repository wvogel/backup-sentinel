"""The conductor's planner: `plan(state) -> list[Action]` (pure).

Level-triggered: it gets the complete observed state every cycle and returns
what to start now; it keeps no memory between calls, reads no clock (time is
`state.now`) and does no I/O. The same state always yields the same actions.

This module holds the backup rules (spec "Backups", "Resources and limits",
"Priorities"). Later rules (prune, GC, verify, sync) are composed into `plan()`
after the backups and see what was chosen in the same plan via `_Occupancy`.
The planner never emits `abort` for a backup or a GC.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from app.services.conductor.model import Action, Cluster, Datastore, DsKey, Guest, Node, Snap, State

# A guest without a usable duration estimate (no vzdump history) sorts as if it
# took a whole day: "no history -> treat as long", and it must not jump ahead
# of guests known to be long.
UNKNOWN_ESTIMATE_S = 24 * 3600

_ACTIVE_MODES = ("active", "dry_run")  # the dry run plans exactly like active
_NEVER = datetime.min.replace(tzinfo=UTC)


def backup_slots(ds: Datastore) -> int:
    """Concurrent backup writers a datastore takes: 2, a slow one 1."""
    return 1 if ds.slow else 2


def expected_backup_s(g: Guest) -> int:
    estimate = g.est_incremental_s if g.bitmap_intact else g.est_full_s
    return estimate if estimate and estimate > 0 else UNKNOWN_ESTIMATE_S


def _snap_end(s: Snap) -> datetime:
    """When a snapshot counts as done: its end, or its start if the end is unknown."""
    return s.ended if s.ended is not None else s.time


def is_due(g: Guest, snaps: Iterable[Snap] | None, cluster: Cluster) -> bool:
    """Daily: no backup that ended within the current backup day. Weekly: none
    that ended within the current backup week. (Running tasks: see `_Occupancy`.)"""
    since = cluster.week_start if g.plan.cadence == "weekly" else cluster.day_start
    return not any(_snap_end(s) >= since for s in snaps or ())


def _last_backup(snaps: Iterable[Snap] | None) -> datetime:
    return max((_snap_end(s) for s in snaps or ()), default=_NEVER)


def _active(until: datetime | None, now: datetime) -> bool:
    """A pause/maintenance switch holds while its limit lies in the future."""
    return until is not None and until > now


@dataclass
class _Occupancy:
    """What runs now plus what this plan has chosen so far (one plan only)."""

    backups_on_ds: dict[DsKey, int] = field(default_factory=dict)
    busy_nodes: set[tuple[int | None, str]] = field(default_factory=set)
    running_groups: set[tuple[str, str, str, str]] = field(default_factory=set)

    @classmethod
    def observe(cls, state: State) -> _Occupancy:
        occ = cls()
        for t in state.tasks:
            if t.kind == "backup":
                occ._add_backup(t.ds, t.ns, t.group, t.node, t.cluster_id)
        return occ

    def _add_backup(self, ds: DsKey, ns: str, group: str, node: str, cluster_id: int | None) -> None:
        # Slots count every backup on the datastore: any namespace, cluster, owner.
        self.backups_on_ds[ds] = self.backups_on_ds.get(ds, 0) + 1
        self.running_groups.add((ds[0], ds[1], ns, group))
        if node:
            self.busy_nodes.add((cluster_id, node))

    def choose(self, action: Action) -> None:
        if action.kind == "start_backup" and action.ds is not None:
            self._add_backup(action.ds, action.ns, action.group, action.node, action.cluster_id)

    def node_busy(self, cluster_id: int, node: str) -> bool:
        # A backup task whose cluster is unknown blocks every node of that name:
        # PVE runs one vzdump per node, and a wrong wait is cheaper than two.
        return (cluster_id, node) in self.busy_nodes or (None, node) in self.busy_nodes

    def ds_backups(self, ds: DsKey) -> int:
        return self.backups_on_ds.get(ds, 0)


@dataclass
class _Ctx:
    state: State
    occ: _Occupancy
    clusters: dict[int, Cluster]
    nodes: dict[tuple[int, str], Node]
    datastores: dict[DsKey, Datastore]
    actions: list[Action] = field(default_factory=list)
    _emitted: set[Action] = field(default_factory=set)

    @classmethod
    def build(cls, state: State) -> _Ctx:
        return cls(
            state=state,
            occ=_Occupancy.observe(state),
            clusters={c.id: c for c in state.clusters},
            nodes={(n.cluster_id, n.name): n for n in state.nodes},
            datastores={d.key: d for d in state.datastores},
        )

    def emit(self, action: Action) -> None:
        if action in self._emitted:
            return
        self._emitted.add(action)
        self.actions.append(action)
        self.occ.choose(action)


def plan(state: State) -> list[Action]:
    ctx = _Ctx.build(state)
    _plan_backups(ctx)
    return list(ctx.actions)


def _cluster_runs_backups(c: Cluster | None, state: State) -> bool:
    return (
        c is not None
        and c.mode in _ACTIVE_MODES
        and not c.stopped
        and not _active(c.pause_until, state.now)
        and not state.global_stopped
        and not _active(state.global_pause_until, state.now)
    )


def _backup_candidates(ctx: _Ctx) -> list[Guest]:
    """Due guests that may be started at all, before resources are checked."""
    out = []
    for g in ctx.state.guests:
        cluster = ctx.clusters.get(g.cluster_id)
        if not g.plan.backup or g.target is None or g.needs_attention:
            continue
        if not _cluster_runs_backups(cluster, ctx.state):
            continue
        if g.target in ctx.occ.running_groups:  # its backup is running right now
            continue
        if is_due(g, ctx.state.snaps.get(g.target), cluster):
            out.append(g)
    return out


def _sort_key(ctx: _Ctx, g: Guest) -> tuple:
    return (
        g.plan.cadence == "weekly",  # all dailies first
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
    if ctx.occ.node_busy(g.cluster_id, g.node):
        return False
    pbs_host, store = g.target[0], g.target[1]
    ds = ctx.datastores.get((pbs_host, store))
    if ds is None or not ds.known:
        return False
    if _active(ctx.state.pbs_maintenance.get(pbs_host), now):
        return False
    return ctx.occ.ds_backups(ds.key) < backup_slots(ds)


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
        if g.attempts >= 1 and _fresh_can_start(ctx, fresh_by_node.get((g.cluster_id, g.node), ())):
            continue
        if not _can_start(ctx, g):
            continue
        if g.attempts >= 1:
            reason = "retry"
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
