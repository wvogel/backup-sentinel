"""Shared factories for the conductor planner tests (neutral names only)."""

from datetime import UTC, datetime, timedelta

from app.services.conductor.model import Cluster, Datastore, Guest, Node, Route, Snap, State, Task
from app.services.conductor.settings import GuestPlan

NOW = datetime(2026, 11, 28, 20, 0, tzinfo=UTC)  # a Saturday evening
DAY_START = datetime(2026, 11, 28, 17, 30, tzinfo=UTC)
WEEK_START = datetime(2026, 11, 27, 17, 30, tzinfo=UTC)  # Friday evening
CYCLE_START = datetime(2026, 11, 27, 17, 0, tzinfo=UTC)  # route cycle: Friday 18:00 local
DS_A = ("pbs-a", "store-a")
DS_B = ("pbs-b", "store-b")
KEEP = {"keep-last": 3}  # the retention `state()` gives every group unless told otherwise


def guest(
    vmid,
    node="pve-node-1",
    *,
    cluster_id=1,
    ds=DS_A,
    ns="",
    cadence="daily",
    inc=600,
    full=3600,
    bitmap=True,
    attempts=0,
    needs_attention=False,
    backup=True,
    target=True,
    offsite=None,
    offsite_ns="",
    route_id=None,
):
    """`offsite` is the offsite DsKey; with it the guest gets an offsite group key."""
    group = f"vm/{vmid}"
    key = (ds[0], ds[1], ns, group) if target else None
    off_key = (offsite[0], offsite[1], offsite_ns, group) if offsite else None
    gplan = GuestPlan(backup, "pbs-a", cadence, None, "", None, None if target else "unknown_storage")
    return Guest(
        cluster_id=cluster_id,
        vmid=vmid,
        group=group,
        node=node,
        plan=gplan,
        target=key,
        offsite=off_key,
        route_id=route_id,
        est_incremental_s=inc,
        est_full_s=full,
        bitmap_intact=bitmap,
        attempts=attempts,
        needs_attention=needs_attention,
    )


def ds(
    key=DS_A,
    *,
    slow=False,
    known=True,
    mode="active",
    gc_interval_days=7,
    recheck_days=30,
    last_gc_end=None,
    pull_namespaces=(),
    verify_every_days=0,
    verify_read_threads=None,
    read_threads_known=True,
    gc_requested_at=None,
):
    return Datastore(
        gc_requested_at=gc_requested_at,
        verify_every_days=verify_every_days,
        verify_read_threads=verify_read_threads,
        read_threads_known=read_threads_known,
        key=key,
        mode=mode,
        slow=slow,
        gc_interval_days=gc_interval_days,
        verify_recheck_days=recheck_days,
        last_gc_end=last_gc_end,
        known=known,
        pull_namespaces=frozenset(pull_namespaces),
    )


def cluster(cid=1, *, mode="active", pause_until=None, stopped=False):
    return Cluster(
        id=cid,
        mode=mode,
        day_start=DAY_START,
        week_start=WEEK_START,
        pause_until=pause_until,
        stopped=stopped,
    )


def node(name="pve-node-1", *, cluster_id=1, online=True, maintenance_until=None):
    return Node(cluster_id=cluster_id, name=name, online=online, maintenance_until=maintenance_until)


def route(
    rid=1,
    *,
    src=DS_A,
    dst=DS_B,
    src_ns="",
    dst_ns="",
    window_open=True,
    window_end=NOW + timedelta(hours=10),
    cycle_start=CYCLE_START,
    longest_window_s=None,
    mode="dry_run",  # stage 4: the route's own switch (the model's default)
):
    return Route(
        id=rid,
        src=(src[0], src[1], src_ns),
        dst=(dst[0], dst[1], dst_ns),
        window_open=window_open,
        window_end=window_end,
        cycle_start=cycle_start,
        longest_window_s=longest_window_s,
        mode=mode,
    )


def task(kind, vmid=None, *, ds_key=DS_A, ns="", node_name="", src=None, ours=True, cluster_id=None, upid=""):
    return Task(
        kind=kind,
        ds=ds_key,
        ns=ns,
        group=f"vm/{vmid}" if vmid is not None else "",
        node=node_name,
        src=src,
        started=NOW - timedelta(minutes=5),
        ours=ours,
        cluster_id=cluster_id,
        upid=upid,
    )


def backup_task(vmid, node_name="pve-node-1", *, ds_key=DS_A, ns="", ours=True, cluster_id=1):
    return task("backup", vmid, ds_key=ds_key, ns=ns, node_name=node_name, ours=ours, cluster_id=cluster_id)


def sync_task(vmid, *, src=DS_A, dst=DS_B, ns="", ours=True, upid="", cluster_id=None):
    return task("sync", vmid, ds_key=dst, ns=ns, src=src, ours=ours, upid=upid, cluster_id=cluster_id)


def snap(ended, *, time=None, verified=None, encrypted=True):
    return Snap(time=time or (ended - timedelta(minutes=10)), ended=ended, verified=verified, encrypted=encrypted)


def vsnap(time, *, verified=NOW - timedelta(days=1), encrypted=True):
    """A snapshot by its start time (ended 10 minutes later), verified a day ago by default."""
    return Snap(time=time, ended=time + timedelta(minutes=10), verified=verified, encrypted=encrypted)


def state(guests, *, nodes=None, datastores=None, clusters=None, tasks=(), snaps=None, retention=None, **kw):
    """`retention` defaults to KEEP for every group in `snaps`."""
    if retention is None:
        retention = {k: dict(KEEP) for k in snaps or {}}
    if nodes is None:
        nodes = tuple({(g.cluster_id, g.node): node(g.node, cluster_id=g.cluster_id) for g in guests}.values())
    return State(
        now=NOW,
        clusters=tuple(clusters or (cluster(),)),
        nodes=tuple(nodes),
        guests=tuple(guests),
        datastores=tuple(datastores or (ds(),)),
        snaps=snaps or {},
        tasks=tuple(tasks),
        retention=retention,
        **kw,
    )


def started(actions):
    return [(a.node, a.group) for a in actions if a.kind == "start_backup"]


def kinds(actions, kind):
    return [a for a in actions if a.kind == kind]
