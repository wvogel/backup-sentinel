"""Backup rules of the conductor planner (pure: state in, actions out)."""

import copy
from datetime import UTC, datetime, timedelta

import pytest

from app.services.conductor.model import Action, Cluster, Datastore, Guest, Node, Snap, State, Task
from app.services.conductor.planner import (
    UNKNOWN_ESTIMATE_S,
    backup_slots,
    expected_backup_s,
    is_due,
    plan,
)
from app.services.conductor.settings import GuestPlan

NOW = datetime(2026, 11, 28, 20, 0, tzinfo=UTC)  # a Saturday evening
DAY_START = datetime(2026, 11, 28, 17, 30, tzinfo=UTC)
WEEK_START = datetime(2026, 11, 27, 17, 30, tzinfo=UTC)  # Friday evening
DS_A = ("pbs-a", "store-a")
DS_B = ("pbs-b", "store-b")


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
):
    group = f"vm/{vmid}"
    key = (ds[0], ds[1], ns, group) if target else None
    gplan = GuestPlan(backup, "pbs-a", cadence, None, "", None, None if target else "unknown_storage")
    return Guest(
        cluster_id=cluster_id,
        vmid=vmid,
        group=group,
        node=node,
        plan=gplan,
        target=key,
        offsite=None,
        route_id=None,
        est_incremental_s=inc,
        est_full_s=full,
        bitmap_intact=bitmap,
        attempts=attempts,
        needs_attention=needs_attention,
    )


def ds(key=DS_A, *, slow=False, known=True, mode="active"):
    return Datastore(
        key=key,
        mode=mode,
        slow=slow,
        gc_interval_days=7,
        verify_recheck_days=30,
        last_gc_end=None,
        known=known,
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


def backup_task(vmid, node_name="pve-node-1", *, ds_key=DS_A, ns="", ours=True, cluster_id=1):
    return Task(
        kind="backup",
        ds=ds_key,
        ns=ns,
        group=f"vm/{vmid}",
        node=node_name,
        src=None,
        started=NOW - timedelta(minutes=5),
        ours=ours,
        cluster_id=cluster_id,
    )


def snap(ended, *, time=None):
    return Snap(time=time or (ended - timedelta(minutes=10)), ended=ended, verified=None, encrypted=True)


def state(guests, *, nodes=None, datastores=None, clusters=None, tasks=(), snaps=None, **kw):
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
        **kw,
    )


def started(actions):
    return [(a.node, a.group) for a in actions if a.kind == "start_backup"]


# --- the brief's cases ---


def test_shortest_first_across_nodes_one_slot():
    long_a = guest(100, "pve-node-1", inc=10 * 3600)
    short_b = guest(101, "pve-node-2", inc=300)
    assert started(plan(state([long_a, short_b], datastores=[ds(slow=True)]))) == [("pve-node-2", "vm/101")]


def test_two_slots_two_nodes():
    guests = [guest(100, "pve-node-1"), guest(101, "pve-node-2")]
    assert sorted(started(plan(state(guests)))) == [("pve-node-1", "vm/100"), ("pve-node-2", "vm/101")]


def test_third_node_waits():
    guests = [guest(100, "pve-node-1", inc=60), guest(101, "pve-node-2", inc=120), guest(102, "pve-node-3", inc=180)]
    assert started(plan(state(guests))) == [("pve-node-1", "vm/100"), ("pve-node-2", "vm/101")]


def test_foreign_backup_occupies_slot():
    guests = [guest(100, "pve-node-1"), guest(101, "pve-node-2")]
    foreign = backup_task(900, "pve-node-9", ns="other", ours=False, cluster_id=None)
    assert started(plan(state(guests, tasks=[foreign], datastores=[ds()]))) == [("pve-node-1", "vm/100")]


def test_node_busy_starts_nothing_on_that_node():
    guests = [guest(100, "pve-node-1"), guest(101, "pve-node-1"), guest(102, "pve-node-2")]
    running = backup_task(100, "pve-node-1")
    assert started(plan(state(guests, tasks=[running]))) == [("pve-node-2", "vm/102")]


def test_backup_ending_after_day_start_counts_for_new_day():
    g = guest(100)
    snaps = {g.target: (snap(DAY_START),)}
    assert not is_due(g, snaps[g.target], cluster())
    assert plan(state([g], snaps=snaps)) == []


def test_backup_ending_one_second_before_day_start_does_not():
    g = guest(100)
    snaps = {g.target: (snap(DAY_START - timedelta(seconds=1)),)}
    assert is_due(g, snaps[g.target], cluster())
    assert started(plan(state([g], snaps=snaps))) == [("pve-node-1", "vm/100")]


def test_weekly_after_dailies():
    weekly_short = guest(100, "pve-node-1", cadence="weekly", inc=60)
    daily_long = guest(101, "pve-node-2", inc=5 * 3600)
    actions = plan(state([weekly_short, daily_long], datastores=[ds(slow=True)]))
    assert started(actions) == [("pve-node-2", "vm/101")]
    assert actions[0].reason == "due_daily"


def test_weekly_not_due_midweek():
    g = guest(100, cadence="weekly")
    after_week_start = WEEK_START + timedelta(hours=2)  # this week, before today's day start
    assert not is_due(g, (snap(after_week_start),), cluster())
    assert is_due(g, (snap(WEEK_START - timedelta(seconds=1)),), cluster())
    weekly = plan(state([g]))
    assert started(weekly) == [("pve-node-1", "vm/100")] and weekly[0].reason == "due_weekly"


def test_bitmap_lost_uses_full_estimate_and_sorts_last():
    lost = guest(100, "pve-node-1", inc=60, full=4 * 3600, bitmap=False)
    intact = guest(101, "pve-node-2", inc=600, full=4 * 3600)
    assert expected_backup_s(lost) == 4 * 3600
    assert expected_backup_s(intact) == 600
    assert started(plan(state([lost, intact], datastores=[ds(slow=True)]))) == [("pve-node-2", "vm/101")]


def test_retry_goes_to_end_of_node_queue():
    retry = guest(100, "pve-node-1", inc=60, attempts=1)
    fresh = guest(101, "pve-node-1", inc=7200)
    actions = plan(state([retry, fresh]))
    assert started(actions) == [("pve-node-1", "vm/101")]
    alone = plan(state([retry]))
    assert started(alone) == [("pve-node-1", "vm/100")] and alone[0].reason == "retry"


def test_needs_attention_is_left_alone():
    g = guest(100, attempts=2, needs_attention=True)
    assert plan(state([g])) == []


def test_unknown_datastore_plans_nothing():
    g = guest(100)
    assert plan(state([g], datastores=[ds(known=False)])) == []


def test_pbs_in_maintenance_waits():
    on_a = guest(100, "pve-node-1")
    on_b = guest(101, "pve-node-2", ds=DS_B)
    st = state([on_a, on_b], datastores=[ds(), ds(DS_B)], pbs_maintenance={"pbs-a": NOW + timedelta(hours=1)})
    assert started(plan(st)) == [("pve-node-2", "vm/101")]
    expired = state([on_a], pbs_maintenance={"pbs-a": NOW - timedelta(seconds=1)})
    assert started(plan(expired)) == [("pve-node-1", "vm/100")]


def test_node_in_maintenance_waits():
    g = guest(100)
    assert plan(state([g], nodes=[node(maintenance_until=NOW + timedelta(minutes=30))])) == []
    assert started(plan(state([g], nodes=[node(maintenance_until=NOW - timedelta(minutes=1))])))


def test_paused_cluster_starts_nothing():
    g = guest(100)
    assert plan(state([g], clusters=[cluster(pause_until=NOW + timedelta(hours=1))])) == []
    assert started(plan(state([g], clusters=[cluster(pause_until=NOW - timedelta(seconds=1))])))


def test_mode_off_plans_nothing():
    g = guest(100)
    assert plan(state([g], clusters=[cluster(mode="off")])) == []


# --- rulings ---


def test_dry_run_plans_like_active():
    g = guest(100)
    assert plan(state([g], clusters=[cluster(mode="dry_run")])) == plan(state([g]))


def test_stopped_cluster_starts_nothing():
    assert plan(state([guest(100)], clusters=[cluster(stopped=True)])) == []


def test_global_stop_and_pause():
    g = guest(100)
    assert plan(state([g], global_stopped=True)) == []
    assert plan(state([g], global_pause_until=NOW + timedelta(minutes=1))) == []
    assert started(plan(state([g], global_pause_until=NOW - timedelta(minutes=1))))


def test_target_none_never_started_and_no_crash():
    broken = guest(100, "pve-node-1", target=False)
    ok = guest(101, "pve-node-2")
    assert started(plan(state([broken, ok]))) == [("pve-node-2", "vm/101")]


def test_backup_off_never_started():
    assert plan(state([guest(100, backup=False)])) == []


def test_missing_datastore_plans_nothing():
    g = guest(100, ds=DS_B)
    assert plan(state([g], datastores=[ds()])) == []


def test_datastore_mode_does_not_gate_backups():
    assert started(plan(state([guest(100)], datastores=[ds(mode="off")])))


def test_offline_or_unknown_node_waits():
    g = guest(100)
    assert plan(state([g], nodes=[node(online=False)])) == []
    assert plan(state([g], nodes=[])) == []


def test_running_backup_of_same_group_is_not_due():
    g = guest(100, "pve-node-1")
    running = backup_task(100, "pve-node-7", ours=False, cluster_id=None)  # moved / manual elsewhere
    assert plan(state([g], tasks=[running], datastores=[ds()])) == []


def test_one_start_per_node_per_plan():
    guests = [guest(100, "pve-node-1", ds=DS_A), guest(101, "pve-node-1", ds=DS_B)]
    actions = plan(state(guests, datastores=[ds(), ds(DS_B)]))
    assert len(started(actions)) == 1


def test_chosen_in_this_plan_counts_against_slots():
    guests = [guest(100, "pve-node-1", inc=60), guest(101, "pve-node-2", inc=120), guest(102, "pve-node-3")]
    running = backup_task(900, "pve-node-9", cluster_id=2)
    assert started(plan(state(guests, tasks=[running]))) == [("pve-node-1", "vm/100")]


def test_slots_are_per_datastore_not_per_pbs():
    other_store = ("pbs-a", "store-b")
    guests = [guest(100, "pve-node-1"), guest(101, "pve-node-2"), guest(102, "pve-node-3", ds=other_store)]
    actions = plan(state(guests, datastores=[ds(), ds(other_store)]))
    assert len(started(actions)) == 3


def test_same_node_name_in_other_cluster_is_independent():
    a = guest(100, "pve-node-1", cluster_id=1)
    b = guest(200, "pve-node-1", cluster_id=2)
    running = backup_task(150, "pve-node-1", cluster_id=1)
    st = state([a, b], clusters=[cluster(1), cluster(2)], tasks=[running], datastores=[ds(DS_A)])
    assert [(x.cluster_id, x.group) for x in plan(st)] == [(2, "vm/200")]


def test_snapshot_without_end_counts_by_its_time():
    g = guest(100)
    late = Snap(time=DAY_START + timedelta(minutes=1), ended=None, verified=None, encrypted=True)
    early = Snap(time=DAY_START - timedelta(minutes=1), ended=None, verified=None, encrypted=True)
    assert not is_due(g, (late,), cluster())
    assert is_due(g, (early,), cluster())


def test_ties_by_oldest_last_backup_then_never_backed_up_first():
    old = guest(100, "pve-node-1")
    newer = guest(101, "pve-node-2")
    never = guest(102, "pve-node-3")
    snaps = {
        old.target: (snap(DAY_START - timedelta(days=3)),),
        newer.target: (snap(DAY_START - timedelta(days=1)),),
    }
    assert [a.group for a in plan(state([old, newer, never], snaps=snaps))] == ["vm/102", "vm/100"]


def test_unknown_estimate_sorts_late():
    unknown = guest(100, "pve-node-1", inc=0, full=0)
    long_known = guest(101, "pve-node-2", inc=5 * 3600)
    assert expected_backup_s(unknown) == UNKNOWN_ESTIMATE_S
    assert started(plan(state([unknown, long_known], datastores=[ds(slow=True)]))) == [("pve-node-2", "vm/101")]


def test_backup_slots():
    assert backup_slots(ds()) == 2
    assert backup_slots(ds(slow=True)) == 1


def test_action_shape():
    g = guest(100, ns="tenant")
    [action] = plan(state([g]))
    assert action == Action(
        kind="start_backup",
        ds=DS_A,
        ns="tenant",
        group="vm/100",
        node="pve-node-1",
        cluster_id=1,
        route_id=None,
        upid="",
        reason="due_daily",
    )


def test_deterministic_and_no_duplicates():
    guests = [guest(100 + i, f"pve-node-{i % 4}", inc=60 * (i % 3)) for i in range(12)]
    st = state(guests, datastores=[ds()])
    first, second = plan(st), plan(st)
    assert first == second
    assert len(first) == len(set(first))
    assert all(a.kind == "start_backup" for a in first)


def test_inputs_not_mutated():
    g = guest(100)
    snaps = {g.target: (snap(DAY_START - timedelta(days=1)),)}
    st = state([g, guest(101, "pve-node-2")], snaps=snaps, tasks=[backup_task(900, "pve-node-9")])
    before = copy.deepcopy(st)
    plan(st)
    assert st == before


def test_switch_ending_exactly_now_no_longer_holds():
    g = guest(100)
    assert started(plan(state([g], clusters=[cluster(pause_until=NOW)])))
    assert started(plan(state([g], nodes=[node(maintenance_until=NOW)])))
    assert started(plan(state([g], pbs_maintenance={"pbs-a": NOW})))
    assert started(plan(state([g], global_pause_until=NOW)))


def test_task_ours_is_required():
    with pytest.raises(TypeError):
        Task(kind="backup", ds=DS_A, ns="", group="vm/1", node="", src=None, started=NOW)


def test_unknown_estimate_sorts_after_known_long_guest():
    unknown = guest(100, "pve-node-1", inc=0, full=0)
    known_long = guest(101, "pve-node-2", inc=8 * 3600)
    assert UNKNOWN_ESTIMATE_S >= 24 * 3600
    assert started(plan(state([unknown, known_long], datastores=[ds(slow=True)]))) == [("pve-node-2", "vm/101")]


def _retry_with_blocked_fresh(fresh_ds, **kw):
    retry = guest(100, "pve-node-1", ds=DS_A, attempts=1)
    fresh = guest(101, "pve-node-1", ds=fresh_ds)
    return plan(state([retry, fresh], **kw))


def test_retry_runs_when_fresh_guest_datastore_unknown():
    actions = _retry_with_blocked_fresh(DS_B, datastores=[ds(), ds(DS_B, known=False)])
    assert [(a.group, a.reason) for a in actions] == [("vm/100", "retry")]


def test_retry_runs_when_fresh_guest_datastore_missing():
    actions = _retry_with_blocked_fresh(DS_B, datastores=[ds()])
    assert [(a.group, a.reason) for a in actions] == [("vm/100", "retry")]


def test_retry_runs_when_fresh_guest_datastore_full():
    full = [backup_task(900, "pve-node-9", ds_key=DS_B, cluster_id=2)]
    actions = _retry_with_blocked_fresh(DS_B, datastores=[ds(), ds(DS_B, slow=True)], tasks=full)
    assert [(a.group, a.reason) for a in actions] == [("vm/100", "retry")]


def test_retry_runs_when_fresh_guest_pbs_in_maintenance():
    actions = _retry_with_blocked_fresh(
        DS_B, datastores=[ds(), ds(DS_B)], pbs_maintenance={"pbs-b": NOW + timedelta(hours=1)}
    )
    assert [(a.group, a.reason) for a in actions] == [("vm/100", "retry")]


def test_retry_still_waits_for_startable_fresh_guest_on_other_datastore():
    actions = _retry_with_blocked_fresh(DS_B, datastores=[ds(), ds(DS_B)])
    assert [(a.group, a.reason) for a in actions] == [("vm/101", "due_daily")]
